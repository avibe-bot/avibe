import { isNativeAppWindow } from '../../lib/desktopShell';
import { useAppLaunch } from '../../apps/useAppLaunch';
import { Fragment, memo, useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { useNavigate } from 'react-router-dom';
import { ChevronDown, GitFork, Info, MessageSquare, Undo2 } from 'lucide-react';
import clsx from 'clsx';
import { useInstanceAuthorization } from '../../context/InstanceAuthorizationContext';
import { useBots } from '../../context/BotsContext';
import type { SessionRuntimeState, VaultRequest, VibeAgentBrief, WorkbenchMessage, WorkbenchSession } from '../../context/ApiContext';
import { isNotifyMessageType, isRetriedFailureNotice, isRetryableFailureNotice, isRetryDoneFailureNotice, isTerminalAgentMessage } from '../../lib/chatMessageTypes';
import { chatRowKind } from '../../lib/chatRowKind';
import { isUnshownInput } from '../../lib/chatTrigger';
import { canBeQuoted } from '../../lib/messageQuotes';
import { downloadFile, fileMeta } from '../../lib/filesApi';
import { isEditableFile, isEditableMeta, previewOverlayKind } from '../../lib/filePreview';
import { recentPathLabel } from '../../lib/editorRecents';
import type { LocalFileLinkTarget } from '../../lib/localFileLinks';
import { isDesktopViewport } from '../../lib/useIsDesktop';
import type { FailureRetryOptions } from './FailureRetry';
import { latestResettableFailureIndex } from '../../lib/botReset';
import { groupHarnessRuns, stableHarnessGroupKeys } from '../../lib/harnessGroups';
import { NoticeFoldBar } from './NoticeFoldBar';
import { findFoldedNoticeId, groupNoticeRuns, stableNoticeGroupKeys } from '../../lib/noticeGroups';
import { prefersReducedMotion } from '../../lib/motion';
import { timestampOrderTimeMs, transcriptOrderTimeMs } from '../../lib/transcriptOrder';
import { anchorForTouched, messageTop, pickScrollAnchor, resolveScrollAnchor, topInContent, type ScrollAnchor } from '../../lib/transcriptScrollAnchor';
import { BeforeCommit, useTranscriptMotion } from '../../lib/transcriptMotion';
import { isMessageRowOffloadEligible, TAIL_KEEP_MOUNTED_COUNT, useTranscriptRowOffload } from './useTranscriptRowOffload';
import { UnreadDivider, UnreadJumpChip } from './ChatUnreadIndicator';
import type { ActiveFindMatch } from '../../lib/chatFind';
import { MessageActions, type EmojiTarget, type MessageDeeds, type TakeBack } from './MessageActions';
import { SelectionQuoteToolbar, type SelectedWords } from './SelectionQuoteToolbar';
import type { TodoChatPlace } from './todo/TodoMarks';
import { sessionReadOnlyReason, transcriptSelectionActions } from './sessionArchived';
import { TranscriptSkeleton } from './ChatTranscriptSkeleton';
import { Skeleton } from '../ui/skeleton';
import { useSkeletonHandover } from '../ui/skeleton-handover';
import { transcriptRowKey } from './usePendingSends';
import { Button } from '../ui/button';
import { HistoryGapMarker } from './ChatOfflineState';
import {
  beginOpenRecord,
  endOpenRecord,
  noteOpenDeliberate,
  noteOpenFlag,
  noteOpenInput,
  noteOpenResize,
  noteOpenWrite,
  type OpenFlagReason,
  type OpenWriteSite,
} from '../../lib/chatOpenRecord';
import { useFileViewer } from '../ui/file-viewer-context';
import { ActivityCard, ActivityChip } from './AgentActivityGroup';
import { shouldShowRunningCard, type ActivityGroup, type ActivityRow } from '../../lib/agentActivity';
import { messageAuthorAgent } from './sessionAgentName';
import { revisionOf, type VisitRevisionTracker } from '../../lib/messageRevision';
import { useReviseLatestEnabled } from '../../lib/useReviseLatestEnabled';
import { hasFace } from '../../lib/seenChats';
import { useModelHubRecovery } from '../../lib/modelHubRecovery';
import { BotConversationEmpty } from './ChatHeaderAndCompose';
import { ForkSourceBanner, HarnessGroupItem, MessageRow, ThinkingBubble } from './ChatMessageRow';
import { useSeenSign } from './useSeenSign';
import { useQuoteJump } from './useQuoteJump';

// Bounded retained transcript window: cap how many message rows stay mounted so a
// long streaming session (or a deep upward scroll) doesn't keep thousands of full
// react-markdown subtrees in the DOM. The trimmed rows stay in SQLite and page
// back in on demand (scroll up re-fetches older; the jump-to-latest button reloads
// the live tail). Generous enough that normal chats never hit it. Enforced at two
// kinds of site: while following the tail, ``appendMessage`` / ``reconcile`` drop
// the OLDEST overflow (above the pinned viewport); while the reader is scrolled up,
// the ingest points (``onMessageNew`` / ``reconcile``) and ``loadOlderMessages``
// detach the live tail (historical-window) instead of growing the DOM with rows
// below the viewport.
export const MAX_RETAINED_MESSAGES = 300;

// Upward input requests the older page while this much history is still above
// the viewport, so it is in hand well before the reader gets to the top. It is
// inserted at the next pause (``whenSettled`` in the Transcript): measured on an
// iPhone (iOS 27), a hard flick covers five screens before a page arrives, and
// the page needs the reader to stop once before the top. Eight screens, and never
// less than OLDER_PREFETCH_MIN_PX.
const OLDER_PREFETCH_SCREENS = 8;
const OLDER_PREFETCH_MIN_PX = 4000;
const olderPrefetchBand = (el: HTMLElement) => Math.max(OLDER_PREFETCH_MIN_PX, el.clientHeight * OLDER_PREFETCH_SCREENS);
// Near the hard top an older page is always asked for (the band paging used
// before the prefetch).
const OLDER_AT_TOP_PX = 120;
// When the transcript counts as at rest (``whenSettled``). Measured on iOS 27,
// momentum can go quiet for up to 300 ms and then move its last pixels, which
// overwrites any write made in between. So rest is the ``scrollend`` iOS sends
// once its own scrolling has really finished, then SETTLE_QUIET_MS; an engine
// without ``scrollend`` waits SETTLE_QUIET_NO_SCROLLEND_MS of silence, and a
// ``scrollend`` that never comes stops counting after SETTLE_SCROLLEND_LOST_MS.
const SETTLE_QUIET_MS = 150;
const SETTLE_QUIET_NO_SCROLLEND_MS = 400;
const SETTLE_SCROLLEND_LOST_MS = 1500;
// The longest a chat's first window waits for the reader to come to rest.
const READER_REST_MAX_MS = 10_000;
// A write that held the reader's place, put back by the platform within this
// long (iOS finishing a scroll animation of its own: measured 80 ms after the
// write), is made once more.
const TAKEBACK_WINDOW_MS = 250;
// iOS also sends ``scrollend`` for a write of ours, 10-30 ms after it, while
// its own momentum goes on (measured on iOS 27). One this soon after our last
// write does not end the platform's scrolling.
const SCROLLEND_AFTER_WRITE_MS = 100;
// "Following the latest message" ends on the reader's own scroll. The reader's
// input is a finger down, a pointer held (a scrollbar drag), or one of their
// events within PERSON_INPUT_GRACE_MS; momentum after a flick continues as long
// as its scroll events follow each other within PERSON_MOMENTUM_GAP_MS (measured
// on iOS 27: momentum can go quiet for up to 300 ms).
//
// A scroll with no such input (a layout shift, a skeleton replaced by rows, a
// platform delivering a scroll late) must never end it, but assistive scrolling
// (VoiceOver, Switch Control, Voice Control, Full Keyboard Access) sends none of
// those events either. What tells them apart is the page: a layout shift comes
// with a change of the scroller's height or its content's, or while the open is
// still loading; an assistive scroll comes on a settled page whose geometry has
// not moved. So an input-less scroll ends the follow only once the open has
// settled (OPEN_SETTLED_MS) and nothing has changed size for GEOMETRY_QUIET_MS.
const PERSON_INPUT_GRACE_MS = 1000;
const PERSON_MOMENTUM_GAP_MS = 400;
const POINTER_HELD_MAX_MS = 15_000;
const OPEN_SETTLED_MS = 2000;
const GEOMETRY_QUIET_MS = 600;
// Maximum downward scrollTop clamp (px) caused by non-user layout shrinkage
// (e.g. WebKit sub-pixel rounding or ChatImage.onLoad aspect-ratio re-measure)
// that may precede content growth without counting as upward reader input.
const SHRINK_CLAMP_MAX_PX = 24;
// The way back to the latest message (the down-arrow) is a short glide the
// reader can see, not a cut: GLIDE_TO_LATEST_MIN_MS for a short way, up to
// GLIDE_TO_LATEST_MAX_MS for GLIDE_TO_LATEST_SCREENS screens, slowing as it
// lands. From further up it cuts to a screen above the bottom first, so it never
// runs long.
const GLIDE_TO_LATEST_MIN_MS = 250;
const GLIDE_TO_LATEST_MAX_MS = 350;
const GLIDE_TO_LATEST_SCREENS = 3;
const easeOutCubic = (p: number) => 1 - (1 - p) ** 3;

// One older page: ``loadOlderMessages`` asks for this many rows.
export const OLDER_PAGE_SIZE = 50;

// Wheel events have no gesture-end event; an idle gap ends a momentum burst.
const PAGING_WHEEL_IDLE_MS = 200;

function transcriptOwnsUpwardInput(target: EventTarget, root: HTMLElement): boolean {
  if (!(target instanceof Element) || !root.contains(target)) return false;
  for (let node: Element | null = target; node && node !== root; node = node.parentElement) {
    if (node.matches('input, textarea, select, [contenteditable]:not([contenteditable="false"]), [role="textbox"]')) return false;
    const style = getComputedStyle(node);
    if (/^(auto|scroll)$/.test(style.overflowY) && node.scrollHeight > node.clientHeight) {
      if (node.scrollTop > 0 || /^(contain|none)$/.test(style.overscrollBehaviorY)) return false;
    }
  }
  return true;
}

/** The held chips with the latest version of every group still listed (a chip already drawn shows its
 *  steps and state at once); groups the held copy does not know yet stay out. */
function mergeChips<T extends { beforeAnchor: Map<string, ActivityGroup[]>; afterAnchor: Map<string, ActivityGroup[]>; topGroups: ActivityGroup[] }>(held: T, latest: T): T {
  const byId = new Map<string, ActivityGroup>();
  for (const group of latest.topGroups) byId.set(group.id, group);
  for (const groups of latest.beforeAnchor.values()) for (const group of groups) byId.set(group.id, group);
  for (const groups of latest.afterAnchor.values()) for (const group of groups) byId.set(group.id, group);
  const swap = (group: ActivityGroup) => byId.get(group.id) ?? group;
  const swapAll = (map: Map<string, ActivityGroup[]>) => new Map([...map].map(([anchor, groups]) => [anchor, groups.map(swap)] as const));
  return { ...held, beforeAnchor: swapAll(held.beforeAnchor), afterAnchor: swapAll(held.afterAnchor), topGroups: held.topGroups.map(swap) };
}

const NO_AGENTS: VibeAgentBrief[] = [];
const NO_IDS: ReadonlySet<string> = new Set();

// A set of message ids the transcript remembers for the open Session only: a
// Session switch reads as empty without an effect to clear it.
function useSessionIdSet(sessionId: string) {
  const [state, setState] = useState<{ sessionId: string; ids: ReadonlySet<string> }>(() => ({
    sessionId,
    ids: NO_IDS,
  }));
  const ids = state.sessionId === sessionId ? state.ids : NO_IDS;
  const update = useCallback(
    (messageIds: readonly string[], include: boolean) => {
      setState((prev) => {
        const next = new Set(prev.sessionId === sessionId ? prev.ids : NO_IDS);
        for (const id of messageIds) {
          if (include) next.add(id);
          else next.delete(id);
        }
        return { sessionId, ids: next };
      });
    },
    [sessionId],
  );
  return [ids, update] as const;
}

interface TranscriptProps {
  messages: WorkbenchMessage[];
  session: WorkbenchSession;
  agentDisplayName: string | null;
  /** The backend the replies come from, resolved through an inherited default. */
  agentBackend?: string | null;
  /** The Agents a reply's recorded author is resolved against (``messageAuthorAgent``). */
  agents?: VibeAgentBrief[];
  working: boolean;
  modelRecovery?: SessionRuntimeState['model_recovery'];
  hasOlder: boolean;
  loadingOlder: boolean;
  /** Saved history ends at the head and the server could not be reached. */
  historyGap: boolean;
  /** Asks for the older page. Whoever inserts rows above the reader awaits
   *  ``whenSettled`` first, so they land, with the write that holds the reader's
   *  place, while the transcript is at rest. */
  onLoadOlder: (whenSettled: () => Promise<void>) => void | Promise<boolean>;
  /** A screen that is not full does not load on by itself yet: another window is on its way. */
  fillHeld?: boolean;
  /** When the last row this chat leaves out came. */
  lastDetailAt?: string | null;
  needsLatestReload: boolean;
  onReloadLatest: () => Promise<boolean>;
  onJumpToLatest?: () => void;
  // Deep-link jump (P5): the message id to scroll to once it's in the DOM, a
  // callback to ack the jump (so it runs once per target), and the id currently
  // highlighted (~3s mint fade on the matching row).
  jumpTarget: string | null;
  onJumpHandled: () => void;
  highlightedId: string | null;
  messageFontSize: number;
  onQuickReply: (
    messageId: string,
    choice: string,
    drawnRevision?: number | null,
  ) => boolean | void | Promise<boolean | void>;
  onFailureRetry?: (messageId: string, options?: FailureRetryOptions) => Promise<boolean>;
  /** His message in a partner's topic that never went out: send it again, or take it away. */
  onQuotaContinuationSettled?: (messageId: string) => Promise<void>;
  onResetConversation?: () => void;
  provisionRequestsByMessage: Map<string, VaultRequest[]>;
  onVaultRequestResolved: () => void;
  onRefreshMessages?: () => void | Promise<void>;
  // Chat-selection toolbar: quote the selection into the composer, or fork +
  // ask in a new session seeded with the quote.
  onQuoteSelection: (words: SelectedWords, message?: WorkbenchMessage) => void;
  /** Answer a whole message, or put an emoji on it. */
  onQuoteMessage?: (message: WorkbenchMessage) => void;
  onReact?: MessageDeeds['onReact'];
  onTakeBack?: TakeBack;
  onAskInNewSession?: (text: string) => void;
  // Archived session: the transcript stays fully readable, but every control
  // that would write to THIS session is withdrawn — an old quick reply would
  // POST a message (409), and Quote would insert into a composer that can never
  // send. Hidden/frozen rather than left clickable-and-erroring.
  readOnly: boolean;
  /** Harness input draws as rows (default). Off in a Bot's conversation with
   *  "Hide details" on, where only what the Bot says shows. */
  showHarnessMessages?: boolean;
  // Owned by ChatPage, driven here: true while the viewport follows the live
  // tail. Lifted so the retained-window trim (ChatPage.appendMessage) can tell
  // when dropping the oldest rows is safe (reader pinned to the bottom).
  followingTailRef: React.MutableRefObject<boolean>;
  /** Set here while mounted: settles once the reader's finger, and the movement it gave the page, are at rest;
   *  at once when they are not moving it. */
  readerRestRef?: React.MutableRefObject<(() => Promise<void>) | null>;
  // Rows the reader sent that are no Message yet (usePendingSends).
  // ``sentRowFollow`` changes on each send, and brings the
  // bottom of the transcript, where the sent row is, into view.
  pendingIds?: ReadonlySet<string>;
  /** Those of them the server has not answered yet, drawn as sending. */
  sendingIds?: ReadonlySet<string>;
  /** Since when a message of his that waits outside the transcript has the eyes. */
  seenLater?: string | null;
  sentRowFollow?: number;
  // Whether a message came in live (the stream delivered it, or the reader sent
  // it here): only such rows enter with motion (lib/transcriptMotion). Without
  // it, every row new to the transcript counts as live.
  isLiveMessage?: (id: string) => boolean;
  /** Go to a message of this chat, loading around it when it is far (a tap on a quote). */
  onGoToMessage?: (messageId: string) => void;
  /** True when `(id, revision)` was raised by a live `message.updated` event (never a read). */
  isLiveRevision?: (id: string, revision: number) => boolean;
  /** Snapshot of pending live `(messageId -> revision)` raises for pre-commit motion capture. */
  getPendingLiveRevisions?: () => ReadonlyMap<string, number>;
  // The transcript is known only in part (a chat opened on what its lists say):
  // the rest of it is a skeleton until the live window lands, and the rows that
  // replace it fade in where it was.
  skeleton?: boolean;
  // Agent Activity panel state (undefined-safe: when ``enabled`` is false the
  // transcript renders exactly as before — the ThinkingBubble and nothing else).
  activity?: {
    enabled: boolean;
    beforeAnchor: Map<string, ActivityGroup[]>;
    afterAnchor: Map<string, ActivityGroup[]>;
    topGroups: ActivityGroup[];
    liveRows: ActivityRow[];
    liveStartedAt: number | null;
    cardExpanded: boolean;
    onToggleCard: () => void;
    onEnable?: () => void;
    onDisable?: () => void;
    expanded: Record<string, boolean>;
    loading: Record<string, boolean>;
    error: Record<string, boolean>;
    onToggleGroup: (group: ActivityGroup) => void;
    onRetryGroup: (group: ActivityGroup) => void;
    showToolCalls: boolean;
    onToggleTools: () => void;
  };
  // Rendered at the end of the scroll content for approval cards and the brief
  // pre-reply window where a provision request has no Agent message to own yet.
  footer?: React.ReactNode;
  /** Optional ref mirrored to the transcript scroll container (for Find reading-position restore). */
  externalScrollRef?: React.MutableRefObject<HTMLDivElement | null>;
  /** In-conversation Find state (avibe-bot/avibe#4238). */
  find?: {
    query: string;
    activeMatch: ActiveFindMatch | null;
    matchedMessageIds: ReadonlySet<string>;
    scrollNonce: number;
  };
  /** Floating overlay mounted above the scroll viewport (desktop Find bar + loading-older pill). */
  findOverlay?: React.ReactNode;
  /** First unread message id frozen once per visit (renders UnreadDivider above it). */
  unreadDividerMessageId?: string | null;
  /** Frozen unread count for the top-right jump chip (matches the Session badge at open). */
  unreadJumpCount?: number;
  /** True while fetching the around_id window for an off-window unread target. */
  unreadJumpLoading?: boolean;
  /** Tap handler for the top-right unread jump chip. */
  onJumpToUnread?: () => void;
  /** Message id to scroll the unread divider to the top of the viewport for. */
  unreadJumpTarget?: string | null;
  /** Called once the unread jump scroll has settled. */
  onUnreadJumpHandled?: () => void;
  /** True once the authoritative bootstrap for this session has hydrated messages. */
  unreadHydrated?: boolean;
  /** Per-visit revision tracker (since-line memo + shown-revision hook). */
  visitRevisions?: VisitRevisionTracker;
  /** Stub/callback invoked once a rewritten bubble's last line has been on screen. */
  onRevisionShown?: (messageId: string, revision: number) => void;
  /** True while this chat surface is actively presented and unobstructed to the reader. */
  surfaceVisible?: boolean;
}

// Exported for tests (like ChatHeaderBar / MessageRow / ThinkingBubble below):
// the older-page trigger is a property of this subtree, and driving it through
// the whole ChatPage would prove it only for one wiring of the props.
const NO_PENDING_ROWS: ReadonlySet<string> = new Set();
const EVERY_ROW_LIVE = () => true;

export const Transcript = memo(function Transcript({
  messages,
  session,
  agentDisplayName,
  agentBackend = null,
  agents = NO_AGENTS,
  working,
  modelRecovery,
  hasOlder,
  loadingOlder,
  historyGap,
  onLoadOlder,
  fillHeld = false,
  lastDetailAt = null,
  needsLatestReload,
  onReloadLatest,
  onJumpToLatest,
  jumpTarget,
  onJumpHandled,
  highlightedId,
  messageFontSize,
  onQuickReply,
  onFailureRetry,
  onQuotaContinuationSettled,
  onResetConversation,
  provisionRequestsByMessage,
  onVaultRequestResolved,
  onRefreshMessages,
  onQuoteSelection,
  onQuoteMessage,
  onReact,
  onTakeBack,
  onAskInNewSession,
  readOnly,
  showHarnessMessages = true,
  followingTailRef,
  readerRestRef,
  pendingIds = NO_PENDING_ROWS,
  sendingIds = NO_PENDING_ROWS,
  seenLater = null,
  sentRowFollow = 0,
  isLiveMessage = EVERY_ROW_LIVE,
  onGoToMessage,
  isLiveRevision,
  getPendingLiveRevisions,
  skeleton = false,
  activity: activityProp,
  footer,
  externalScrollRef,
  find,
  findOverlay,
  unreadDividerMessageId = null,
  unreadJumpCount = 0,
  unreadJumpLoading = false,
  onJumpToUnread,
  unreadJumpTarget = null,
  onUnreadJumpHandled,
  unreadHydrated = false,
  visitRevisions,
  onRevisionShown,
  surfaceVisible = true,
}: TranscriptProps) {
  const { t, i18n } = useTranslation();
  const { instanceKind } = useInstanceAuthorization();
  const reviseLatestEnabled = useReviseLatestEnabled();
  const recovery = useModelHubRecovery(modelRecovery, working);
  // A Bot's empty conversation shows who it is (docs/plans/bots.md D5).
  const botsState = useBots();
  const { botForSession, botForHandle, displayName: botDisplayName } = botsState;
  // Who answers here: the Bot whose main chat this is, or whose topic.
  const conversationBot = session.visibility === 'topic' ? botForHandle(session.partner) : botForSession(session.id);
  const todoPlace = useMemo<TodoChatPlace>(() => ({
    sessionId: session.id,
    partner: session.visibility === 'topic' ? (session.partner ?? null) : (conversationBot?.handle ?? null),
    topic: session.visibility === 'topic' ? (session.title ?? null) : null,
    title: session.title ?? null,
    agentBackend: agentBackend ?? session.agent_backend ?? null,
    // Ended restorable partner topics keep the composer writable so sending restores them,
    // but to-do mutations are rejected with 409 topic_ended while archived.
    readOnly: Boolean(readOnly || sessionReadOnlyReason(session) !== null),
  }), [agentBackend, conversationBot?.handle, readOnly, session]);
  const navigate = useNavigate();
  const launchApp = useAppLaunch('chat-attachment');
  const fileViewer = useFileViewer();
  const openLocalFile = useCallback(async (target: LocalFileLinkTarget) => {
    const pathLabel = recentPathLabel(target.path);
    const desktop = isDesktopViewport() || isNativeAppWindow();
    const openPreview = (name: string, size: number | null, mime: string | null, ext: string | null) => {
      if (desktop) {
        void launchApp({ appId: 'preview', title: name, params: { path: target.path, name, ...(mime ? { mime } : {}) } });
      } else if (fileViewer) {
        fileViewer.open({ kind: 'local', path: target.path, name, size, mime, ext });
      } else {
        downloadFile(target.path);
      }
    };
    const openEditor = (filename: string, mtime: number | null) => {
      const launch = { ...target, filename, mtime };
      if (desktop) void launchApp({ appId: 'editor', title: filename, params: launch });
      else navigate('/apps/editor', { state: launch });
    };

    try {
      const meta = await fileMeta(target.path);
      if (previewOverlayKind(meta)) {
        openPreview(meta.name || pathLabel, meta.size, meta.mime, meta.ext);
      } else if (isEditableMeta(meta)) {
        openEditor(meta.name || pathLabel, meta.mtime);
      } else {
        downloadFile(target.path);
      }
    } catch {
      // Mirror the File Browser's name-only fallback when metadata is unavailable.
      const fallback = { kind: 'file', name: pathLabel, size: null };
      if (previewOverlayKind(fallback)) openPreview(pathLabel, null, null, null);
      else if (isEditableFile(fallback)) openEditor(pathLabel, null);
      else downloadFile(target.path);
    }
  }, [fileViewer, navigate, launchApp]);
  const selectionActions = transcriptSelectionActions(session, readOnly);
  // Whoever may write here may also put an emoji on a message.
  const react = !readOnly && selectionActions.quote ? onReact : undefined;
  const [pickEmojiFor, setPickEmojiFor] = useState<EmojiTarget | null>(null);
  const latestRetryBoundary = useMemo(
    () => messages.reduce((last, message, index) =>
      message.type === 'user' || message.type === 'harness' || isRetryableFailureNotice(message)
        ? index : last, -1),
    [messages],
  );
  const lastDetailTime = timestampOrderTimeMs(lastDetailAt ?? '');
  const latestResetFailureIndex = useMemo(() => latestResettableFailureIndex(messages), [messages]);
  const replyBot = conversationBot;
  const replyBotName = replyBot ? botDisplayName(replyBot) : null;
  const replyBotAvatar = replyBot?.avatar ?? null;
  const forkSourceSessionId =
    typeof session.metadata?.fork_source_session_id === 'string'
      ? session.metadata.fork_source_session_id
      : null;
  const forkSourceSessionTitle =
    typeof session.metadata?.fork_source_session_title === 'string' &&
    session.metadata.fork_source_session_title.trim()
      ? session.metadata.fork_source_session_title.trim()
      : null;
  const isForkedSession = session.metadata?.created_via === 'session_fork';
  const forkSourceBanner =
    isForkedSession && forkSourceSessionId ? (
      <ForkSourceBanner sourceSessionId={forkSourceSessionId} sourceTitle={forkSourceSessionTitle} />
    ) : null;
  // One line at the head of a shared transcript saying why the bubbles below
  // now carry names (ui/design: chat/conversation/organization). Organization instances only — on a
  // personal one there is nothing to explain.
  const organizationNotice =
    instanceKind === 'organization' ? (
      <div className="flex h-10 shrink-0 items-center gap-2 rounded-lg border border-mint/20 bg-mint-soft px-3.5 text-[12px] font-medium text-mint-ink">
        <Info className="size-4 shrink-0" />
        <span className="truncate">{t('chat.organizationNotice')}</span>
      </div>
    ) : null;
  const scrollRef = useRef<HTMLDivElement | null>(null);
  const contentRef = useRef<HTMLDivElement | null>(null);
  // Set just before a programmatic deep-link jump scroll and cleared once it
  // settles. While set, the manual scroll-anchor (captureAnchor + the
  // ResizeObserver restore) early-returns so it can't fight the jump — the jump
  // moves scrollTop to center the target, and the anchor logic would otherwise
  // immediately yank it back to the row it had remembered. A ref (not state) so
  // the scroll handler + observer read it synchronously with no re-render.
  const suppressAnchorRef = useRef(false);
  // Shared with ChatPage so retained-window trimming and scroll restoration
  // agree synchronously on whether the reader is following the live tail.
  const pinnedRef = followingTailRef;
  // While the user has scrolled UP to read history (not pinned), remember the
  // topmost row still in view and how far its top sits below the viewport top, so
  // any later content resize can put that exact row back where it was. This is a
  // manual scroll-anchor: iOS Safari still ships no CSS ``overflow-anchor``, so a
  // late-loading image would otherwise shift the page out from under the reader.
  const anchorRef = useRef<ScrollAnchor | null>(null);
  const lastSessionRef = useRef<string | null>(null);
  const [showJump, setShowJump] = useState(false);
  const [unreadChipVisible, setUnreadChipVisible] = useState(false);
  const unreadChipDismissedRef = useRef(false);
  const unreadChipEvaluatedForRef = useRef<string | null>(null);
  // Whether the transcript is actually scrollable. Measured by the same
  // ResizeObserver that owns the anchor restore, so it needs no observer of its
  // own and is fresh in the commit that changes either side of the comparison. Null: not on screen.
  const [historyOverflows, setHistoryOverflows] = useState<boolean | null>(null);
  // Surfaces a failed older-page fetch. Without it the spinner simply vanishes,
  // which is indistinguishable from reaching the start of history — and a failure
  // adds no content, so nothing moves and the trigger below has no change to react
  // to. The explicit retry is the affordance for a reader who stays put.
  const [olderLoadFailed, setOlderLoadFailed] = useState(false);
  // The gap clears when the chat reloads from the server: the failure that
  // showed it goes with it (the reset React documents for a changed prop).
  const [gapShown, setGapShown] = useState(historyGap);
  if (gapShown !== historyGap) {
    setGapShown(historyGap);
    if (!historyGap) setOlderLoadFailed(false);
  }
  // Input can arrive again before the parent's loading prop commits.
  const loadInFlightRef = useRef(false);
  const lastScrollTopRef = useRef(0);
  const touchYRef = useRef<number | null>(null);
  // The current touch is what stopped following the tail (``settleTouch``).
  const touchLeftTailRef = useRef(false);
  // What ``whenSettled`` reads: fingers on the screen, the last scroll, and the
  // waits it has not released yet.
  const touchesRef = useRef(0);
  const lastScrollAtRef = useRef(Number.NEGATIVE_INFINITY);
  const settleWaitersRef = useRef(new Set<() => void>());
  // The platform has scrolled since its last ``scrollend``.
  const scrollingRef = useRef(false);
  // The last scroll the platform made went past the bottom (the rubber band);
  // until it comes to rest, its own animation owns the position.
  const bottomBounceRef = useRef(false);
  // The last write that held the reader's place, in case the platform puts it
  // back, and the reader's last input (touch, wheel, key, pointer) since which
  // a move is theirs.
  const takebackRef = useRef<{ from: number; to: number; at: number } | null>(null);
  const lastWriteAtRef = useRef(Number.NEGATIVE_INFINITY);
  const pendingWriteScrollEndRef = useRef(false);
  const lastInputAtRef = useRef(Number.NEGATIVE_INFINITY);
  // The reader's own input (see PERSON_INPUT_GRACE_MS): when it last happened,
  // whether a pointer is held, and the last scroll event that was theirs.
  const personInputAtRef = useRef(Number.NEGATIVE_INFINITY);
  const personScrollAtRef = useRef(Number.NEGATIVE_INFINITY);
  // When a pointer went down on the transcript and has not come up (0: none).
  const pointerHeldRef = useRef(0);
  const notePersonInput = useCallback(() => {
    personInputAtRef.current = performance.now();
    noteOpenInput();
  }, []);
  const personDriving = useCallback(() => {
    const at = performance.now();
    // A pointer whose release was never delivered stops counting after a while.
    if (touchesRef.current > 0 || (pointerHeldRef.current > 0 && at - pointerHeldRef.current < POINTER_HELD_MAX_MS)) return true;
    return at - personInputAtRef.current < PERSON_INPUT_GRACE_MS || at - personScrollAtRef.current < PERSON_MOMENTUM_GAP_MS;
  }, []);
  // When this chat opened, and the scroller's size (height of its content and of
  // itself) as last seen, with when it last changed.
  const openedAtRef = useRef(Number.NEGATIVE_INFINITY);
  const geometryRef = useRef({ sh: 0, ch: 0, changedAt: Number.NEGATIVE_INFINITY });
  const noteGeometry = useCallback((el: HTMLElement) => {
    const g = geometryRef.current;
    // The transcript came back into view (a Show Page closed, a surface shown): it is opening again.
    if (g.ch === 0 && el.clientHeight > 0) openedAtRef.current = performance.now();
    if (g.sh !== el.scrollHeight || g.ch !== el.clientHeight) {
      g.sh = el.scrollHeight;
      g.ch = el.clientHeight;
      g.changedAt = performance.now();
    }
  }, []);
  // Whether a scroll with no input from the reader may end the follow: the open
  // has settled and the geometry has not moved (see OPEN_SETTLED_MS).
  const settledAndStill = useCallback((el: HTMLElement) => {
    const at = performance.now();
    const g = geometryRef.current;
    return at - openedAtRef.current >= OPEN_SETTLED_MS
      && at - g.changedAt >= GEOMETRY_QUIET_MS
      && g.sh === el.scrollHeight
      && g.ch === el.clientHeight;
  }, []);
  const pinWhenSettledRef = useRef(false);
  const setScrollNode = useCallback(
    (node: HTMLDivElement | null) => {
      const changed = scrollRef.current !== node;
      scrollRef.current = node;
      if (externalScrollRef) externalScrollRef.current = node;
      if (changed) {
        lastScrollTopRef.current = node ? Math.max(0, node.scrollTop) : 0;
        takebackRef.current = null;
        bottomBounceRef.current = false;
        scrollingRef.current = false;
        pinWhenSettledRef.current = false;
        pendingWriteScrollEndRef.current = false;
      }
    },
    [externalScrollRef],
  );
  const pagingGestureRef = useRef<{
    kind: 'pointer' | 'wheel' | 'touch' | 'keyboard';
    consumed: boolean;
    at: number;
  } | null>(null);
  const setFollowingTail = useCallback(
    (next: boolean, reason: OpenFlagReason) => {
      if (pinnedRef.current !== next) noteOpenFlag(next, reason);
      pinnedRef.current = next;
    },
    [pinnedRef],
  );
  // The conversation's motion (docs/plans/web-ui-motion.md M1–M4): it reads
  // where the conversation was on screen before a commit (BeforeCommit,
  // rendered below), and moves what the commit brought in or took away after the
  // restore, without touching either.
  const motion = useTranscriptMotion({
    scrollRef,
    columnRef: contentRef,
    pinnedRef,
    sessionId: session.id,
    reviseLatestEnabled,
    surfaceVisible,
    getPendingLiveRevisions,
  });
  const loadOlderRef = useRef(onLoadOlder);
  const reloadLatestRef = useRef(onReloadLatest);
  // Read by the glide to the latest message as it lands: rows that came in
  // while it ran can have detached the live tail from the window.
  const needsLatestReloadRef = useRef(needsLatestReload);

  useEffect(() => {
    loadOlderRef.current = onLoadOlder;
  }, [onLoadOlder]);

  useEffect(() => {
    reloadLatestRef.current = onReloadLatest;
  }, [onReloadLatest]);
  useLayoutEffect(() => {
    needsLatestReloadRef.current = needsLatestReload;
  }, [needsLatestReload]);
  const hasOlderRef = useRef(hasOlder);
  useLayoutEffect(() => {
    hasOlderRef.current = hasOlder;
  }, [hasOlder]);
  // Where the open stands when it settles, for the record of an open that ended
  // away from the bottom (lib/chatOpenRecord): numbers only.
  const measureOpen = useCallback(() => {
    const el = scrollRef.current;
    // Nothing to measure while the transcript has no viewport (a hidden Chat
    // surface under a Show Page).
    if (!el || el.clientHeight === 0) return null;
    const rows = contentRef.current?.querySelectorAll('[data-message-id], [data-harness-members], [data-notice-members]');
    const newest = rows && rows.length > 0 ? rows[rows.length - 1].getBoundingClientRect() : null;
    const view = el.getBoundingClientRect();
    return {
      fromBottom: Math.max(0, el.scrollHeight - el.clientHeight - el.scrollTop),
      newestInView: !newest || (newest.bottom > view.top && newest.top < view.bottom),
      pinned: pinnedRef.current,
      rows: rows?.length ?? 0,
      hasOlder: hasOlderRef.current,
      historical: needsLatestReloadRef.current,
    };
  }, [pinnedRef]);

  // Whenever the loaded window stops reaching the live tail — a search deep-link
  // window OR the retained-window cap detaching the tail while the reader is
  // scrolled up — force the jump-to-latest control visible. handleScroll only
  // recomputes ``showJump`` on scroll events, so a detach with no subsequent
  // scroll (the cap dropping an incoming row) would otherwise leave the reader
  // with no way back to the live tail until they scroll again.
  useEffect(() => {
    if (needsLatestReload) setShowJump(true);
  }, [needsLatestReload]);

  // A reply arrives atomically as a persisted ``result`` row (no streaming card),
  // and a Turn may reply more than once (input steered into it is answered in the
  // same Turn), so the thinking bubble shows until the Turn ends: ``working``
  // settles only from turn.end or the authoritative turn-state poll, so a late
  // row from an older Turn cannot clear Stop for a newer one. A failure terminal
  // (a legacy ``error`` or a structured backend-failure ``notify``) hides it at
  // once, since it is the Turn's end. A failure notice whose Retry was admitted
  // no longer ends it: the retried work is the response now, and Vibey's
  // in-place retry adds no row after the notice.
  // The settled-turn chips (the Activity summary is a read of its own, so they land after the rows)
  // sit above what the reader looks at. A chip that arrives while the platform is still carrying the
  // reader (momentum after a flick, the top bounce) moves their rows by its height, and the write that
  // holds their place is taken back by iOS while it scrolls (see ``isAtRest``): the page jumps, once
  // for every group that lands. So from the first scroll the page did not write itself, while the
  // reader is not following the tail, the chips as drawn are held: groups that are new wait for rest,
  // as an older page does, and are drawn together with the one write at rest that always holds. What
  // a chip already drawn shows (its steps, its state) is current at once. A reader following the tail,
  // or at rest, is never held, and nothing is held in the common case: no extra commit.
  const chipsBefore = activityProp?.beforeAnchor;
  const chipsAfter = activityProp?.afterAnchor;
  const chipsTop = activityProp?.topGroups;
  const settledChips = useMemo(() => {
    if (!chipsBefore || !chipsAfter || !chipsTop) return null;
    const ids: string[] = chipsTop.map((group) => group.id);
    for (const groups of chipsBefore.values()) for (const group of groups) ids.push(group.id);
    for (const groups of chipsAfter.values()) for (const group of groups) ids.push(group.id);
    return { session: session.id, beforeAnchor: chipsBefore, afterAnchor: chipsAfter, topGroups: chipsTop, ids: ids.sort().join('|') };
  }, [chipsBefore, chipsAfter, chipsTop, session.id]);
  type SettledChips = NonNullable<typeof settledChips>;
  const [heldChips, setHeldChips] = useState<SettledChips | null>(null);
  const drawnChipsRef = useRef<SettledChips | null>(settledChips);
  const activityEnabledRef = useRef(false);
  const activityIsEnabled = Boolean(activityProp?.enabled);
  useLayoutEffect(() => {
    activityEnabledRef.current = activityIsEnabled;
  }, [activityIsEnabled]);
  // The platform is carrying the reader: from the first scroll the page did not write itself, until rest.
  const carriedRef = useRef(false);
  const chips = useMemo(
    () => (heldChips && settledChips && heldChips.session === settledChips.session && heldChips.ids !== settledChips.ids
      ? mergeChips(heldChips, settledChips)
      : settledChips),
    [heldChips, settledChips],
  );
  useLayoutEffect(() => {
    drawnChipsRef.current = chips;
  });
  // The props as they are, unless chips are held back: then the held lists stand in for them.
  const heldView = useMemo(
    () => (activityProp && heldChips && chips !== settledChips
      ? { ...activityProp, beforeAnchor: chips!.beforeAnchor, afterAnchor: chips!.afterAnchor, topGroups: chips!.topGroups }
      : null),
    [activityProp, heldChips, chips, settledChips],
  );
  const activity = heldView ?? activityProp;
  const lastMessage = messages.length > 0 ? messages[messages.length - 1] : null;
  const lastIsAgentTerminal =
    !!lastMessage && isTerminalAgentMessage(lastMessage) && !isRetriedFailureNotice(lastMessage);
  // The running Activity card replaces the ThinkingBubble. It renders only while a
  // turn is in flight (``working``) AND the live buffer is non-empty and current-gen
  // (round-4 clause). Gating on ``working`` makes a stale buffer — e.g. one left by
  // a dropped turn.end that the idle poll recovered — invisible by construction.
  const liveActive = !!activity?.enabled && activity.liveRows.length > 0;
  const showActivityCard = shouldShowRunningCard(!!activity?.enabled, working, activity?.liveRows.length ?? 0);
  const showThinking = working && (!lastIsAgentTerminal || recovery.active) && !liveActive;
  const quoteJump = useQuoteJump({ sessionId: session.id, goTo: onGoToMessage, jumpTarget, scrollRef });
  const { forget: forgetWayBack } = quoteJump;
  // The eyes on his last message that the instance has, and their way into the face that answers it.
  // In a topic nothing here tells of the partner's work, for it stands in its main chat; the dot on its avatar does. Read in
  // topics alone: every partner's start and end draws anew whoever reads it.
  const atWork = working || (session.visibility === 'topic' && botsState.statusBySession[conversationBot?.session_id ?? ''] === 'running');
  const seenSign = useSeenSign({
    sessionId: session.id, messages, toTheEnd: !needsLatestReload, known: Boolean(unreadHydrated), later: seenLater, working: showThinking, atWork, isLive: isLiveMessage, columnRef: contentRef,
  });
  // Render one settled-turn chip (before/after its anchor message, or at the top).
  // Plain render helper (not a component) so it stays referentially simple. Next
  // to its message a chip is a transcript item of its own, keyed by its group for
  // good: it enters with the message it hangs on, and the scroller can hold it.
  // One with no message renders above the history, which a page of older rows
  // goes in under: like the rest of that chrome it is no item and no anchor.
  const renderActivityChip = (group: ActivityGroup) =>
    activity ? (
      <ActivityChip
        key={group.id}
        itemKey={group.anchorMessageId ? `activity:${group.id}` : undefined}
        itemFor={group.anchorMessageId ?? undefined}
        group={group}
        expanded={!!activity.expanded[group.id]}
        loading={!!activity.loading[group.id]}
        error={!!activity.error[group.id]}
        onToggleGroup={activity.onToggleGroup}
        onRetryGroup={activity.onRetryGroup}
        showToolCalls={activity.showToolCalls}
        onToggleTools={activity.onToggleTools}
        onDisableActivity={activity.onDisable}
      />
    ) : null;
  // Runs of Harness input fold into one group (docs/plans/workbench-refinements.md
  // §3), and runs of consecutive status/failure notices fold upward above their
  // newest notice. Which groups are open is this page's memory for the open
  // Session only: a group is open while any of its members is in the set, so it
  // stays open as it grows at either end, and a Session switch starts every group
  // collapsed.
  const harnessItems = useMemo(
    () => groupHarnessRuns(messages, { hasOlder, hideHarness: !showHarnessMessages }),
    [messages, hasOlder, showHarnessMessages],
  );
  const foldNotices = sessionReadOnlyReason(session) !== 'system';
  const activityEnabled = Boolean(activity?.enabled);
  const activityBeforeAnchor = activity?.beforeAnchor;
  const activityAfterAnchor = activity?.afterAnchor;
  const transcriptItems = useMemo(
    () => groupNoticeRuns(harnessItems, {
      enabled: foldNotices,
      hasBeforeActivity: activityEnabled && activityBeforeAnchor
        ? (id) => (activityBeforeAnchor.get(id)?.length ?? 0) > 0
        : undefined,
      hasAfterActivity: activityEnabled && activityAfterAnchor
        ? (id) => (activityAfterAnchor.get(id)?.length ?? 0) > 0
        : undefined,
    }),
    [harnessItems, foldNotices, activityEnabled, activityBeforeAnchor, activityAfterAnchor],
  );
  // Group keys carried from the previous grouping, so a group keeps its element
  // as it grows (see ``stableHarnessGroupKeys`` / ``stableNoticeGroupKeys``).
  // Updated during render, the React pattern for state derived from the previous
  // render's state.
  const [harnessKeys, setHarnessKeys] = useState(() => ({
    items: harnessItems,
    keys: stableHarnessGroupKeys(harnessItems, new Map()),
  }));
  let harnessGroupKeys = harnessKeys.keys;
  if (harnessKeys.items !== harnessItems) {
    harnessGroupKeys = stableHarnessGroupKeys(harnessItems, harnessKeys.keys);
    setHarnessKeys({ items: harnessItems, keys: harnessGroupKeys });
  }
  const [noticeKeys, setNoticeKeys] = useState(() => ({
    items: transcriptItems,
    keys: stableNoticeGroupKeys(transcriptItems, new Map()),
  }));
  let noticeGroupKeys = noticeKeys.keys;
  if (noticeKeys.items !== transcriptItems) {
    noticeGroupKeys = stableNoticeGroupKeys(transcriptItems, noticeKeys.keys);
    setNoticeKeys({ items: transcriptItems, keys: noticeGroupKeys });
  }
  // Memories for the open Session: which Harness groups, single Harness rows,
  // and consecutive notice runs the reader has opened.
  const [openGroupIds, setGroupIdsOpen] = useSessionIdSet(session.id);
  const [openRowIds, setRowIdsOpen] = useSessionIdSet(session.id);
  const [openNoticeGroupIds, setNoticeGroupIdsOpen] = useSessionIdSet(session.id);
  const setHarnessRowOpen = useCallback(
    (messageId: string, open: boolean) => setRowIdsOpen([messageId], open),
    [setRowIdsOpen],
  );
  const messageById = useMemo(() => {
    const map = new Map<string, WorkbenchMessage>();
    for (const message of messages) map.set(message.id, message);
    return map;
  }, [messages]);
  const removedFallback = t('common.removedAssistant');
  const rowAuthorMetaById = useMemo(() => {
    const map = new Map<string, { agentDisplayName: string | null; agentBackend: string | null; sourceBotName: string | null }>();
    for (const message of messages) {
      // A reply keeps the Agent that wrote it, which a switch may have replaced.
      // Never borrow the session's name for a reply marked removed without a
      // per-message snapshot: pass the localized removed-assistant fallback only.
      const author = message.author === 'agent'
        ? messageAuthorAgent(message, agents, removedFallback)
        : null;
      const rowAgentDisplayName = author
        ? author.displayName
        : message.author_display_state === 'removed'
          ? removedFallback
          : agentDisplayName;
      const sourceBot = message.source_session_id ? botForSession(message.source_session_id) : undefined;
      const sourceBotName = sourceBot ? botDisplayName(sourceBot) : null;
      map.set(message.id, {
        agentDisplayName: rowAgentDisplayName,
        agentBackend: author?.backend ?? agentBackend,
        sourceBotName,
      });
    }
    return map;
  }, [messages, agents, removedFallback, agentDisplayName, agentBackend, botForSession, botDisplayName]);
  const offloadIneligibleIds = useMemo(() => {
    const set = new Set<string>();
    for (const message of messages) {
      const vaultReqs = provisionRequestsByMessage.get(message.id);
      if (!isMessageRowOffloadEligible(message, { hasVaultRequests: Boolean(vaultReqs && vaultReqs.length > 0) })) {
        set.add(message.id);
      }
    }
    return set;
  }, [messages, provisionRequestsByMessage]);
  const activeFindMessageId = find?.activeMatch?.messageId ?? null;
  const findQueryTrimmed = find?.query?.trim() ?? '';
  const findMatchedMessageIds = find?.matchedMessageIds;
  const offloadPinnedIds = useMemo(() => {
    const set = new Set<string>();
    const tailStart = Math.max(0, messages.length - TAIL_KEEP_MOUNTED_COUNT);
    for (let i = tailStart; i < messages.length; i += 1) {
      set.add(messages[i].id);
    }
    for (const id of pendingIds) set.add(id);
    if (seenSign.id) set.add(seenSign.id);
    if (highlightedId) set.add(highlightedId);
    if (jumpTarget) set.add(jumpTarget);
    if (unreadJumpTarget) set.add(unreadJumpTarget);
    if (unreadDividerMessageId) set.add(unreadDividerMessageId);
    if (findQueryTrimmed && findMatchedMessageIds) {
      for (const id of findMatchedMessageIds) set.add(id);
      if (activeFindMessageId) set.add(activeFindMessageId);
    }
    for (const id of openRowIds) set.add(id);
    for (const id of openGroupIds) set.add(id);
    return set;
  }, [
    messages,
    pendingIds,
    seenSign.id,
    highlightedId,
    jumpTarget,
    unreadJumpTarget,
    unreadDividerMessageId,
    findQueryTrimmed,
    findMatchedMessageIds,
    activeFindMessageId,
    openRowIds,
    openGroupIds,
  ]);
  // A deep link or search hit opens the group it lands in, in the render that
  // carries it (so the jump below finds the row) and for good.
  if (jumpTarget && !openGroupIds.has(jumpTarget)) setGroupIdsOpen([jumpTarget], true);
  const foldedJumpNoticeId = findFoldedNoticeId(transcriptItems, jumpTarget);
  if (foldedJumpNoticeId && !openNoticeGroupIds.has(foldedJumpNoticeId)) {
    setNoticeGroupIdsOpen([foldedJumpNoticeId], true);
  }
  // An active in-conversation Find match inside a collapsed Harness group, row,
  // or folded notice run opens it so the highlighted text is visible to the reader.
  if (activeFindMessageId && !openGroupIds.has(activeFindMessageId)) {
    const inGroup = transcriptItems.some(
      (item) => item.kind === 'harnessGroup' && item.members.some(({ message }) => message.id === activeFindMessageId),
    );
    if (inGroup) setGroupIdsOpen([activeFindMessageId], true);
  }
  if (activeFindMessageId && !openRowIds.has(activeFindMessageId)) {
    const activeRow = messageById.get(activeFindMessageId);
    if (activeRow && chatRowKind(activeRow).kind === 'harness') {
      setRowIdsOpen([activeFindMessageId], true);
    }
  }
  const foldedFindNoticeId = findFoldedNoticeId(transcriptItems, activeFindMessageId);
  const activeFindNoticeToken = foldedFindNoticeId
    ? `${session.id}:${find?.scrollNonce ?? 0}:${foldedFindNoticeId}`
    : null;
  const [lastAutoOpenedNoticeFind, setLastAutoOpenedNoticeFind] = useState<string | null>(null);
  if (activeFindNoticeToken !== lastAutoOpenedNoticeFind) {
    setLastAutoOpenedNoticeFind(activeFindNoticeToken);
    if (foldedFindNoticeId && !openNoticeGroupIds.has(foldedFindNoticeId)) {
      setNoticeGroupIdsOpen([foldedFindNoticeId], true);
    }
  }
  // What the reader is reading is not folded away under them: a row they opened
  // that a new message turns into a group opens that group, and keeps it open
  // after they close the row again.
  const groupsHoldingOpenRows = useMemo(
    () =>
      transcriptItems.flatMap((item) =>
        item.kind === 'harnessGroup'
        && item.members.some(({ message }) => openRowIds.has(message.id))
        && !item.members.some(({ message }) => openGroupIds.has(message.id))
          ? item.members.map(({ message }) => message.id)
          : [],
      ),
    [transcriptItems, openRowIds, openGroupIds],
  );
  if (groupsHoldingOpenRows.length > 0) setGroupIdsOpen(groupsHoldingOpenRows, true);
  // Collapsing from below the fold removes the row the scroll anchor holds, so
  // the group's head is brought back into view once it commits (see the layout
  // effect next to the anchor restore).
  const revealHarnessGroupRef = useRef<string | null>(null);
  // Offload far-off-screen settled message bodies on long transcripts (>60 rows)
  // once their exact height is measured, keeping every `[data-message-id]` wrapper
  // in DOM for scroll anchoring, motion, and E2E invariants.
  const offloadedHeights = useTranscriptRowOffload({
    sessionId: session.id,
    messages,
    messageById,
    messageFontSize,
    layoutVariantKey: `${i18n?.language ?? ''}:${instanceKind ?? ''}`,
    scrollRef,
    contentRef,
    disabled: skeleton,
    pinnedIds: offloadPinnedIds,
    ineligibleIds: offloadIneligibleIds,
  });
  // Index of the newest user message in the loaded transcript, or -1 if none.
  // Any revised Bot row before this index has already been answered by the
  // owner, so it must never show the since-line (even if latched earlier in
  // this visit).
  const lastUserMessageIndex = useMemo(() => {
    for (let i = messages.length - 1; i >= 0; i -= 1) {
      if (chatRowKind(messages[i]).kind === 'user') return i;
    }
    return -1;
  }, [messages]);
  // What came after his words answers them, also before the instance has said so.
  const lastAnswerIndex = useMemo(() => messages.reduce((last, each, index) => (hasFace(each) ? index : last), -1), [messages]);
  // Which messages show what they point at: a chosen quote always, an answer when something the reader sees stands
  // between the two. Above the first loaded row nobody knows what stands. It shows its quote, and keeps it for this
  // visit when the page above lands: a line too many moves nothing under the reader's eyes, a line that goes would.
  const [quotesAtSeam, setQuotesAtSeam] = useSessionIdSet(session.id);
  const { quotesShown, seam } = useMemo(() => {
    const shown = new Set<string>();
    let unknown: string | null = null;
    let above: string | null = null;
    for (const message of messages) {
      if (isUnshownInput(message) || (!showHarnessMessages && chatRowKind(message).kind === 'harness')) continue;
      if (message.quote && (!message.quote.answers || message.quote.message_id !== above || quotesAtSeam.has(message.id))) shown.add(message.id);
      if (above === null && hasOlder && message.quote?.answers) unknown = message.id;
      above = message.id;
    }
    return { quotesShown: shown, seam: unknown };
  }, [messages, hasOlder, showHarnessMessages, quotesAtSeam]);
  if (seam && !quotesAtSeam.has(seam)) setQuotesAtSeam([seam], true);
  // One transcript row with the Activity chips positioned relative to it: 'before'
  // it (done/failed, hugging the reply from above) and 'after' it (interrupted, or
  // a Turn that did not reply, just below its trigger). A Harness group draws its
  // members through this too, so an opened member looks exactly as it would alone.
  const renderTranscriptRow = (
    message: WorkbenchMessage,
    index: number,
    options?: { omitBeforeActivity?: boolean; omitUnreadDivider?: boolean; disableOffload?: boolean },
  ) => {
    const before = activity?.enabled && !options?.omitBeforeActivity
      ? activity.beforeAnchor.get(message.id)
      : undefined;
    const after = activity?.enabled ? activity.afterAnchor.get(message.id) : undefined;
    const showDividerHere = !options?.omitUnreadDivider && unreadDividerMessageId === message.id;
    const authorMeta = rowAuthorMetaById.get(message.id);
    if (isUnshownInput(message)) {
      // Input for the Agent alone draws no row of its own, only the steps that hang on it.
      return (
        <>
          {showDividerHere && <UnreadDivider />}
          {before?.map((group) => renderActivityChip(group))}
          {after?.map((group) => renderActivityChip(group))}
        </>
      );
    }
    const rowOffloadedHeight =
      options?.disableOffload || offloadPinnedIds.has(message.id) || offloadIneligibleIds.has(message.id)
        ? null
        : (offloadedHeights.get(message.id) ?? null);
    return (
      <>
        {showDividerHere && <UnreadDivider />}
        {before?.map((group) => renderActivityChip(group))}
        <MessageRow
          message={message}
          sessionWorkdir={session.workdir}
          sessionAgentDisplayName={session.agent_display_name}
          sessionAgentName={session.agent_name}
          sessionAgentBackend={session.agent_backend}
          replyBotName={replyBotName}
          replyBotAvatar={replyBotAvatar}
          sourceBotName={authorMeta?.sourceBotName ?? null}
          agentDisplayName={authorMeta?.agentDisplayName ?? agentDisplayName}
          agentBackend={authorMeta?.agentBackend ?? agentBackend}
          messageFontSize={messageFontSize}
          onQuickReply={onQuickReply}
          onFailureRetry={onFailureRetry}
          onQuotaContinuationSettled={onQuotaContinuationSettled}
          onResetConversation={
            onResetConversation && index === latestResetFailureIndex ? onResetConversation : undefined
          }
          retryDisabled={
            isNotifyMessageType(message.type)
            && (working || index < latestRetryBoundary || transcriptOrderTimeMs(message) < lastDetailTime || isRetryDoneFailureNotice(message))
          }
          vaultRequests={provisionRequestsByMessage.get(message.id)}
          onVaultRequestResolved={onVaultRequestResolved}
          onRefreshMessages={onRefreshMessages}
          onOpenLocalFile={openLocalFile}
          readOnly={readOnly}
          endTopicReadOnly={Boolean(readOnly || sessionReadOnlyReason(session) !== null)}
          highlighted={message.id === highlightedId}
          findQuery={
            find?.query?.trim() && find.matchedMessageIds.has(message.id) ? find.query : undefined
          }
          findActiveOccurrence={
            find?.activeMatch?.messageId === message.id && find.matchedMessageIds.has(message.id)
              ? find.activeMatch.occurrenceInMessage
              : null
          }
          harnessOpen={openRowIds.has(message.id)}
          onHarnessOpenChange={setHarnessRowOpen}
          pending={sendingIds.has(message.id)}
          quoteShown={quotesShown.has(message.id)}
          onOpenQuote={quoteJump.open}
          onReact={react}
          seen={message.id !== seenSign.id ? undefined : seenSign.live ? 'live' : 'still'}
          seenAtWork={message.id === seenSign.id && atWork}
          unanswered={index > lastAnswerIndex ? message.unanswered : undefined}
          enterClassName={rowHandover}
          onDepart={motion.depart}
          offloadedHeight={rowOffloadedHeight}
          visitRevisions={visitRevisions}
          onRevisionShown={onRevisionShown}
          transcriptScrollRef={scrollRef}
          transcriptHydrated={unreadHydrated}
          surfaceVisible={(revisionOf(message) ?? 0) > 1 ? surfaceVisible : true}
          answeredByLaterUser={(revisionOf(message) ?? 0) > 1 && index < lastUserMessageIndex}
          followingTailRef={pinnedRef}
        />
        {after?.map((group) => renderActivityChip(group))}
      </>
    );
  };
  // With Harness rows hidden, a conversation that holds nothing else reads as new.
  const empty = !skeleton && (showHarnessMessages ? messages.length === 0 : transcriptItems.length === 0 && !hasOlder) && !working
    && !(activity?.enabled && activity.topGroups.length > 0);  // Work that a topic began, before a word was said here.
  // Rows that replace the skeleton fade in where it was (ui/design: system/skeleton).
  const rowHandover = useSkeletonHandover(skeleton);
  // The end-of-history line answers "why did paging stop?" — a question only a
  // reader who actually scrolled can have asked. A chat that fits the viewport
  // never paged, so there the same line is noise rather than an answer.
  const atHistoryStart = !hasOlder && historyOverflows === true;

  // Capture the topmost (partly) visible row as the restore anchor. Viewport-
  // relative rects keep this correct regardless of the scroll container's padding;
  // it breaks at the first visible row, so the common case (reading near the top of
  // the loaded window) is a couple of reads. Called from the scroll handler while
  // the user is reading history, so the anchor is always fresh when a resize lands.
  // ``pickScrollAnchor`` owns which elements qualify: the chrome rendered above
  // ``messages.map`` below is disqualified, because a prepended page lands beneath
  // it and it therefore restores nothing (see the module's own note).
  const captureAnchor = useCallback(() => {
    // A programmatic jump is in flight — don't record an anchor mid-jump (the
    // restore would later snap back to it and undo the jump).
    if (suppressAnchorRef.current) return;
    const el = scrollRef.current;
    const content = contentRef.current;
    if (!el || !content) return;
    const viewport = el.getBoundingClientRect();
    anchorRef.current = pickScrollAnchor(
      content.children as unknown as ArrayLike<HTMLElement>,
      { top: viewport.top, bottom: viewport.bottom },
      content.getBoundingClientRect().top,
      content,
    );
  }, []);

  // Rows inserted above the reader need a scroll write to hold their place, and
  // iOS takes a write back while it is still moving the transcript itself:
  // measured on iOS 27, the top bounce took back every one, and momentum most.
  // The reader then lands on the top of the page that just arrived. A write at
  // rest always held, so rows above the reader wait for rest: no finger down,
  // the platform's own scrolling over (see SETTLE_QUIET_MS), and not pulled
  // past either end.
  const isAtRest = useCallback(() => {
    const el = scrollRef.current;
    if (!el) return true;
    const quiet = performance.now() - lastScrollAtRef.current;
    const ended = 'onscrollend' in window
      ? !scrollingRef.current || quiet >= SETTLE_SCROLLEND_LOST_MS
      : quiet >= SETTLE_QUIET_NO_SCROLLEND_MS;
    return touchesRef.current === 0
      && quiet >= SETTLE_QUIET_MS
      && ended
      && el.scrollTop >= 0
      && el.scrollTop <= el.scrollHeight - el.clientHeight + 1;
  }, []);
  const whenSettled = useCallback(() => new Promise<void>((resolve) => {
    const check = () => {
      if (!isAtRest() && settleWaitersRef.current.has(finish)) {
        timer = window.setTimeout(check, 50);
        return;
      }
      finish();
    };
    let timer = 0;
    const finish = () => {
      window.clearTimeout(timer);
      settleWaitersRef.current.delete(finish);
      resolve();
    };
    settleWaitersRef.current.add(finish);
    check();
  }), [isAtRest]);
  // For what the page itself puts in above the reader (a chat's first window). It costs time only: a finger
  // that never lifts, or whose lifting was never told, does not keep it away.
  useLayoutEffect(() => {
    if (!readerRestRef) return undefined;
    const atRest = () => (personDriving()
      ? Promise.race([whenSettled(), new Promise<void>((resolve) => { window.setTimeout(resolve, READER_REST_MAX_MS); })])
      : Promise.resolve());
    readerRestRef.current = atRest;
    return () => {
      if (readerRestRef.current === atRest) readerRestRef.current = null;
    };
  }, [personDriving, readerRestRef, whenSettled]);
  // The platform is carrying the reader: hold the chips as drawn until rest (see above).
  const carryReader = useCallback(() => {
    // Activity off: no chips will ever come, so nothing is tracked, held or re-rendered on the scroll path.
    if (carriedRef.current || !activityEnabledRef.current) return;
    carriedRef.current = true;
    setHeldChips(drawnChipsRef.current);
    void whenSettled().then(() => {
      carriedRef.current = false;
      setHeldChips(null);
    });
  }, [whenSettled]);

  // A small downward clamp (e.g. a 1–4 px WebKit aspect-ratio re-measure on
  // ChatImage.onLoad, or sub-pixel DPR rounding) followed by content growth
  // leaves scrollTop slightly below lastScrollTopRef while almost the entire
  // bottomGap is new growth rather than upward scrolling. Treat that as a
  // clamp, not the reader leaving the tail, when no reader input occurred.
  const isShrinkClamp = useCallback(
    (drop: number, gap: number) => (
      touchesRef.current === 0
      && !bottomBounceRef.current
      && !takebackRef.current
      && lastInputAtRef.current <= lastWriteAtRef.current
      && drop > 0
      && drop <= SHRINK_CLAMP_MAX_PX
      && gap > drop + 1
    ),
    [],
  );

  // Every write here is made only when something actually moved: a scroll write
  // that changes nothing still interrupts a touch on iOS.
  const restoreScrollPosition = useCallback((options?: { fromScroll?: boolean }) => {
    const el = scrollRef.current;
    if (!el || suppressAnchorRef.current || jumpTarget || unreadJumpTarget) return;
    const fromScroll = options?.fromScroll === true;
    const bottomGap = el.scrollHeight - el.clientHeight - el.scrollTop;
    const drop = lastScrollTopRef.current - el.scrollTop;
    // A browser can move the scroller before it delivers the corresponding
    // scroll event. If a live commit lands in that gap, the ref still says the
    // reader follows the tail and the pinned branch would write the reader
    // back to the bottom. The current position is authoritative here: a gap
    // away from the bottom means the reader has already left the tail, but only
    // the reader's own input (or a scroll on a settled, unmoving page) says so: a
    // scroll nobody made while the layout moves is put right below.
    if (pinnedRef.current
      && (personDriving() || settledAndStill(el))
      && drop > 0.5
      && !isShrinkClamp(drop, bottomGap)
      && bottomGap > 1
      && !bottomBounceRef.current
      && !takebackRef.current) {
      setFollowingTail(false, personDriving() ? 'person-scroll' : 'scroll-without-input');
      captureAnchor();
    }
    if (pinnedRef.current) {
      if (bottomGap > 0.5) {
        if (bottomBounceRef.current && !isAtRest()) {
          // The rubber band at the bottom takes a write back (iOS 27): pin
          // the new bottom once it has come to rest.
          if (!pinWhenSettledRef.current) {
            pinWhenSettledRef.current = true;
            void whenSettled().then(() => {
              pinWhenSettledRef.current = false;
              bottomBounceRef.current = false;
              const now = scrollRef.current;
              if (!now || !pinnedRef.current || suppressAnchorRef.current) return;
              if (now.scrollHeight - now.clientHeight - now.scrollTop > 0.5) {
                const from = now.scrollTop;
                now.scrollTop = now.scrollHeight;
                noteOpenWrite('bounce-pin', now, from, now.scrollTop);
                lastWriteAtRef.current = performance.now();
                pendingWriteScrollEndRef.current = true;
              }
              lastScrollTopRef.current = Math.max(0, now.scrollTop);
            });
          }
        } else {
          const from = el.scrollTop;
          el.scrollTop = el.scrollHeight;
          noteOpenWrite('restore-pin', el, from, el.scrollTop);
          lastWriteAtRef.current = performance.now();
          pendingWriteScrollEndRef.current = true;
        }
      }
    } else {
      const anchor = anchorRef.current;
      const content = contentRef.current;
      // The anchored row may have re-mounted elsewhere (a Harness row an older
      // page made a group member); follow the message, not the element, and
      // hold the new one from here, its place in its own terms (lib/layoutBox).
      const target = anchor && content ? resolveScrollAnchor(anchor, content) : null;
      if (!anchor || !target || !content) return;
      anchorRef.current = target;
      // Both positions are inside the content, so only content that moved above
      // the anchor counts — never the reader's own scrolling since it was taken.
      // Where the layout puts it, not where it is drawn: a row a disclosure above it still pushes down moves
      // on screen without anything above it changing size (lib/layoutBox).
      const currentTop = topInContent(target.el, content.getBoundingClientRect().top, content);
      const delta = currentTop - target.top;
      if (fromScroll ? Math.abs(delta) <= 1 : Math.abs(delta) < 0.5) return;
      const before = el.scrollTop;
      el.scrollTop += delta;
      noteOpenWrite('anchor-hold', el, before, el.scrollTop);
      const applied = el.scrollTop - before;
      // An anchor inside a message can move while its message's top stands, so the message's place is read anew.
      const rowTop = messageTop(target, content);
      takebackRef.current = { from: before, to: el.scrollTop, at: performance.now() };
      lastWriteAtRef.current = takebackRef.current.at;
      pendingWriteScrollEndRef.current = true;
      // Held from here: the shift is compensated and must not be again. What
      // the scroll position could not take (a fraction of a device pixel) stays
      // owed, so fractions do not add up over a run of shifts; anything larger
      // (the position clamped) is dropped rather than retried on every commit.
      // When the anchor itself stayed in view across the clamp (for example an
      // upward notice expansion clamping at the bottom before async details
      // finish growing the rows above it), keep holding that element at its
      // current layout position instead of handing the anchor to the top row.
      if (Math.abs(delta - applied) >= 1) {
        const viewport = el.getBoundingClientRect();
        const targetRect = target.el.getBoundingClientRect();
        if (targetRect.bottom > viewport.top && targetRect.top < viewport.bottom) {
          anchorRef.current = {
            ...target,
            top: currentTop,
            rowTop: rowTop ?? (target.rowTop === undefined ? undefined : target.rowTop + delta),
          };
        } else {
          captureAnchor();
        }
      } else {
        anchorRef.current = {
          ...target,
          top: target.top + applied,
          rowTop: rowTop ?? (target.rowTop === undefined ? undefined : target.rowTop + applied),
        };
      }
    }
    // A programmatic adjustment must not look like upward input when its
    // queued scroll event is delivered.
    lastScrollTopRef.current = Math.max(0, el.scrollTop);
  }, [captureAnchor, isAtRest, isShrinkClamp, jumpTarget, personDriving, pinnedRef, settledAndStill, setFollowingTail, whenSettled]);

  // Jump to the exact bottom and resume following. Instant, not smooth: a smooth
  // glide emits intermediate scroll events that would flip the pin off mid-flight
  // and, if content grows during the glide, land short of the true bottom.
  // The glide to the latest message (``glideToLatest``) while it runs or waits
  // for rest. Anything else that moves the transcript (a sent message, a jump to
  // a search result, another chat) stops it first, so it never writes over them.
  const glideRef = useRef<{ frame: number } | null>(null);
  const stopGlideToLatest = useCallback(() => {
    const glide = glideRef.current;
    if (!glide) return;
    glideRef.current = null;
    cancelAnimationFrame(glide.frame);
  }, []);

  const scrollToBottom = useCallback((reason: OpenFlagReason = 'open', site: OpenWriteSite = 'open-pin') => {
    const el = scrollRef.current;
    if (!el) return;
    if (el.scrollHeight - el.clientHeight - el.scrollTop > 0.5) {
      const from = el.scrollTop;
      el.scrollTop = el.scrollHeight;
      noteOpenWrite(site, el, from, el.scrollTop);
      lastWriteAtRef.current = performance.now();
      pendingWriteScrollEndRef.current = true;
    }
    lastScrollTopRef.current = Math.max(0, el.scrollTop);
    takebackRef.current = null;
    setFollowingTail(true, reason);
    anchorRef.current = null;
    setShowJump(false);
  }, [setFollowingTail]);

  // The reader sent a message: it is the last row, so follow the tail to it,
  // also from a scrolled-up position, the way a sent message lands in any chat.
  useEffect(() => {
    if (!sentRowFollow) return undefined;
    forgetWayBack();
    stopGlideToLatest();
    const id = requestAnimationFrame(() => scrollToBottom('sent'));
    return () => cancelAnimationFrame(id);
  }, [sentRowFollow, forgetWayBack, scrollToBottom, stopGlideToLatest]);

  // Jump-to-latest handler behind the down-arrow button. A search result that
  // was not already loaded installs a centered historical window; its loaded
  // bottom is not necessarily the live tail. In that state, ask ChatPage to swap
  // in a fresh tail window first, then scroll after the rows commit.
  // The glide is the scroller's own writes, one a frame, toward a bottom read
  // again each frame (rows still arriving are followed into). It starts only
  // with the transcript at rest, since iOS takes back writes made while it
  // moves the transcript itself (momentum, the rubber band), and it gives way at
  // once to the reader: a finger, the wheel, a key, or a pointer stops it where
  // it is. Following the tail starts at the bottom, not before, so the
  // conversation's own glide (transcriptMotion) does not run on top of it.
  const glideToLatest = useCallback(() => {
    stopGlideToLatest();
    if (prefersReducedMotion()) {
      scrollToBottom('glide', 'glide');
      return;
    }
    const glide = { frame: 0 };
    glideRef.current = glide;
    const run = (): void => {
      const el = scrollRef.current;
      if (!el || glideRef.current !== glide) return;
      const screen = el.clientHeight;
      const far = screen * GLIDE_TO_LATEST_SCREENS;
      let distance = el.scrollHeight - el.clientHeight - el.scrollTop;
      if (distance <= 1) {
        glideRef.current = null;
        scrollToBottom('glide', 'glide');
        return;
      }
      setFollowingTail(false, 'glide');
      anchorRef.current = null;
      if (distance > far) {
        noteOpenWrite('glide', el, el.scrollTop, el.scrollHeight - el.clientHeight - screen);
        el.scrollTop = el.scrollHeight - el.clientHeight - screen;
        lastScrollTopRef.current = Math.max(0, el.scrollTop);
        distance = el.scrollHeight - el.clientHeight - el.scrollTop;
      }
      const start = el.scrollTop;
      const duration = GLIDE_TO_LATEST_MIN_MS
        + (GLIDE_TO_LATEST_MAX_MS - GLIDE_TO_LATEST_MIN_MS) * Math.min(1, distance / far);
      const startedAt = performance.now();
      const step = () => {
        const current = scrollRef.current;
        if (!current || glideRef.current !== glide) return;
        const progress = Math.min(1, Math.max(0, (performance.now() - startedAt) / duration));
        const end = current.scrollHeight - current.clientHeight;
        current.scrollTop = start + (end - start) * easeOutCubic(progress);
        if (progress >= 1) noteOpenWrite('glide', current, start, current.scrollTop);
        lastScrollTopRef.current = Math.max(0, current.scrollTop);
        if (progress < 1) {
          glide.frame = requestAnimationFrame(step);
          return;
        }
        // At the retained-window cap, a row that arrived while the glide ran
        // (following was off) detached the live tail: the bottom reached is
        // not the latest. Install the latest window and glide on into it,
        // unless the reader took over meanwhile.
        if (needsLatestReloadRef.current) {
          void reloadLatestRef.current().then((installed) => {
            if (installed && glideRef.current === glide) glide.frame = requestAnimationFrame(run);
            else if (glideRef.current === glide) glideRef.current = null;
          });
          return;
        }
        glideRef.current = null;
        scrollToBottom('glide', 'glide');
      };
      glide.frame = requestAnimationFrame(step);
    };
    if (isAtRest()) run();
    else void whenSettled().then(run);
  }, [isAtRest, scrollToBottom, setFollowingTail, stopGlideToLatest, whenSettled]);

  const jumpToLatest = useCallback(() => {
    forgetWayBack();
    onJumpToLatest?.();
    if (!needsLatestReload) {
      glideToLatest();
      return;
    }
    void reloadLatestRef.current().then((installed) => {
      if (installed) requestAnimationFrame(() => glideToLatest());
    });
  }, [forgetWayBack, needsLatestReload, glideToLatest, onJumpToLatest]);
  useEffect(() => stopGlideToLatest, [stopGlideToLatest]);

  // The one path that starts an older-page load, so upward input and the
  // retry affordance cannot drift apart on how a failure is recorded.
  // Fingers on the screen, counted over the whole document: a finger that went
  // down on the transcript can still be on the screen after one lifted
  // elsewhere, and a touch that ends outside it never reaches its handlers.
  useEffect(() => {
    const lifted = (event: Event) => {
      touchesRef.current = (event as TouchEvent).touches.length;
    };
    const count = (event: TouchEvent) => {
      touchesRef.current = event.touches.length;
      // A touch starting or ending on the transcript is the reader's: what scrolls after it is
      // theirs. One elsewhere (the composer, the header) is not.
      if (event.target instanceof Node && scrollRef.current?.contains(event.target)) notePersonInput();
      // A finger on the screen takes over from any rubber band, and from the
      // glide to the latest message.
      if (event.type === 'touchstart') {
        // Where the finger lies can leave the page meanwhile, and its lifting is then told to that element alone.
        for (const type of ['touchend', 'touchcancel'] as const) event.target?.addEventListener(type, lifted, { once: true, passive: true });
        if (!pinnedRef.current) carryReader();
        bottomBounceRef.current = false;
        lastInputAtRef.current = performance.now();
        stopGlideToLatest();
      }
    };
    const types = ['touchstart', 'touchend', 'touchcancel'] as const;
    for (const type of types) document.addEventListener(type, count, { capture: true, passive: true });
    const release = () => {
      if (pointerHeldRef.current === 0) return;
      pointerHeldRef.current = 0;
      personInputAtRef.current = performance.now();
    };
    const drop = () => { pointerHeldRef.current = 0; };
    document.addEventListener('pointerup', release, true);
    document.addEventListener('pointercancel', release, true);
    window.addEventListener('blur', drop);
    window.addEventListener('contextmenu', drop, true);
    return () => {
      for (const type of types) document.removeEventListener(type, count, { capture: true });
      document.removeEventListener('pointerup', release, true);
      document.removeEventListener('pointercancel', release, true);
      window.removeEventListener('blur', drop);
      window.removeEventListener('contextmenu', drop, true);
    };
  }, [carryReader, notePersonInput, pinnedRef, stopGlideToLatest]);
  // Unmounting releases every wait: the page's own guards discard what it read.
  useEffect(() => {
    const waiters = settleWaitersRef.current;
    return () => {
      for (const finish of [...waiters]) finish();
    };
  }, []);

  const runLoadOlder = useCallback(() => {
    if (!hasOlder || loadingOlder || loadInFlightRef.current || jumpTarget) return;
    const requestingSession = session.id;
    loadInFlightRef.current = true;
    if (pagingGestureRef.current) pagingGestureRef.current.consumed = true;
    // As on a scroll: settle a pending shift before the anchor is re-taken.
    if (!pinnedRef.current) restoreScrollPosition();
    setFollowingTail(false, 'older-page');
    captureAnchor();
    setOlderLoadFailed(false);
    void Promise.resolve(loadOlderRef.current(whenSettled)).then((ok) => {
      if (lastSessionRef.current !== requestingSession) return;
      loadInFlightRef.current = false;
      const el = scrollRef.current;
      if (ok === false && el && el.scrollTop <= olderPrefetchBand(el)) setOlderLoadFailed(true);
    });
  }, [captureAnchor, hasOlder, jumpTarget, loadingOlder, pinnedRef, restoreScrollPosition, session.id, setFollowingTail, whenSettled]);

  // A screen that is not full has nothing to scroll, so it asks for the pages before it by itself, up to the window's
  // cap: a page may draw as little as one folded line. The reader stays at the tail.
  useEffect(() => {
    const el = scrollRef.current;
    if (!el || el.clientHeight === 0 || historyOverflows || el.scrollHeight > el.clientHeight + 1) return;
    if (skeleton || fillHeld || !hasOlder || loadingOlder || loadInFlightRef.current || olderLoadFailed || jumpTarget) return;
    if (messages.length + OLDER_PAGE_SIZE > MAX_RETAINED_MESSAGES) return;
    const requestingSession = session.id;
    loadInFlightRef.current = true;
    void Promise.resolve(loadOlderRef.current(whenSettled)).then((ok) => {
      if (lastSessionRef.current !== requestingSession) return;
      loadInFlightRef.current = false;
      if (ok === false) setOlderLoadFailed(true);
    });
  }, [fillHeld, hasOlder, historyOverflows, jumpTarget, loadingOlder, messages, olderLoadFailed, session.id, skeleton, whenSettled]);

  // Beyond that, only upward input asks for another page. Settling a request or changing
  // layout is not a new request, even if the viewport remains near the top.
  // At the retained-window cap, a page that lands drops the newest rows (see
  // ``loadOlderMessages``). Ahead of the top, a page is asked for only while
  // those rows are at least a screen below the viewport, so it can never take
  // away rows the reader is looking at, nor the row their position is held by.
  const olderPageWouldDropNearbyRows = useCallback((el: HTMLElement) => {
    const dropped = messages.length + OLDER_PAGE_SIZE - MAX_RETAINED_MESSAGES;
    if (dropped <= 0) return false;
    const id = messages[Math.max(0, messages.length - dropped)].id.replace(/["\\]/g, '\\$&');
    const row = contentRef.current?.querySelector<HTMLElement>(`[data-message-id="${id}"], [data-harness-members~="${id}"], [data-notice-members~="${id}"]`);
    if (!row) return true;
    const viewport = el.getBoundingClientRect();
    return row.getBoundingClientRect().top < viewport.bottom + el.clientHeight;
  }, [messages]);

  const maybeLoadOlder = useCallback(() => {
    const el = scrollRef.current;
    if (!el || el.scrollTop > olderPrefetchBand(el) || olderLoadFailed || suppressAnchorRef.current) return;
    if (el.scrollTop > OLDER_AT_TOP_PX && olderPageWouldDropNearbyRows(el)) return;
    const gesture = pagingGestureRef.current;
    if (gesture?.consumed) return;
    // A gesture made during an outstanding request is consumed too, rather
    // than becoming a queued request when the page settles mid-gesture.
    if (gesture) gesture.consumed = true;
    runLoadOlder();
  }, [olderLoadFailed, olderPageWouldDropNearbyRows, runLoadOlder]);

  const handleScroll = () => {
    const el = scrollRef.current;
    if (!el) return;
    const now = performance.now();
    lastScrollAtRef.current = now;
    const preDistance = el.scrollHeight - el.scrollTop - el.clientHeight;
    const drop = lastScrollTopRef.current - el.scrollTop;
    // The event of a write of ours (nothing moved since, within sub-pixel
    // WebKit rounding) or a small layout shrink-clamp before late growth with
    // no user input is not the platform or reader scrolling away from the tail.
    const ownWrite = el.scrollTop >= 0 && Math.abs(el.scrollTop - lastScrollTopRef.current) <= 0.5;
    const ownWritePending = ownWrite && lastWriteAtRef.current > lastInputAtRef.current;
    const shrinkClamp = pinnedRef.current && isShrinkClamp(drop, preDistance);
    const person = personDriving();
    if (person && !ownWrite && !shrinkClamp) personScrollAtRef.current = now;
    // A scroll the page did not write, with the reader off the tail: the platform carries them.
    if (!ownWrite && !shrinkClamp && !pinnedRef.current) carryReader();
    if (!ownWrite && !shrinkClamp) {
      scrollingRef.current = true;
      pendingWriteScrollEndRef.current = false;
    }
    // If our own tail-pin write's queued scroll event (or a shrink-clamp
    // preceding async growth) lands after more content already grew
    // scrollHeight (e.g. images, activity chips, bootstrap, or expanded failure
    // details), catch up to the new bottom instead of mistaking the gap for the
    // reader leaving.
    if ((ownWritePending || shrinkClamp) && pinnedRef.current) {
      restoreScrollPosition();
      return;
    }
    // iOS finishing a scroll animation of its own can put back the position from
    // before a write that held the reader's place (measured: the last pixel of
    // momentum, 80 ms after a page went in). With no finger down that is not the
    // reader: the write is made once more, and nothing else here reads the move.
    const takeback = takebackRef.current;
    if (takeback && !ownWrite) {
      takebackRef.current = null;
      if (touchesRef.current === 0 && lastInputAtRef.current < takeback.at && now - takeback.at < TAKEBACK_WINDOW_MS
        && Math.abs(takeback.to - takeback.from) >= 2 && Math.abs(el.scrollTop - takeback.from) < 2) {
        const from = el.scrollTop;
        el.scrollTop = takeback.to;
        noteOpenWrite('takeback', el, from, el.scrollTop);
        lastWriteAtRef.current = now;
        pendingWriteScrollEndRef.current = true;
        lastScrollTopRef.current = Math.max(0, el.scrollTop);
        return;
      }
    }
    // This scroll has no input from the reader behind it (no finger, wheel, key
    // or pointer, no momentum of theirs). While the open is settling, or the
    // geometry moved with it, it is a layout shift or a late scroll event: stay
    // on the bottom through it. On a settled page that has not moved it is
    // assistive scrolling, which leaves the bottom like any other.
    const leaving = person || settledAndStill(el);
    if (pinnedRef.current && !leaving) {
      noteGeometry(el);
      restoreScrollPosition();
      setShowJump(false);
      return;
    }
    const movingUp = Math.max(0, el.scrollTop) < lastScrollTopRef.current;
    const movingDown = Math.max(0, el.scrollTop) > lastScrollTopRef.current;
    // Content above the anchor can have moved in this same frame, ahead of the
    // ResizeObserver, which is delivered after scroll events (an image landing
    // mid-fling). Compensate it against the anchor it moved before the anchor
    // moves on with the reader: re-capturing first would take the shift for
    // where the reader is.
    if (!pinnedRef.current) restoreScrollPosition({ fromScroll: true });
    const top = Math.max(0, el.scrollTop);
    lastScrollTopRef.current = top;
    const distance = el.scrollHeight - el.scrollTop - el.clientHeight;
    if (distance < -0.5) bottomBounceRef.current = true;
    // The rubber band at the bottom settling, with no finger down, is not the
    // reader leaving the tail, even where content that grew meanwhile puts the
    // bottom further down (it is pinned once the band comes to rest).
    const settlingAtBottom = bottomBounceRef.current && touchesRef.current === 0;
    // Near the bottom keeps us "following", but any upward move off the bottom is
    // the reader leaving the tail: following stops at once, so a row streaming in
    // cannot pull them back while they start to scroll up. (Content shrinking at
    // the bottom clamps scrollTop upward too, but leaves the reader at the
    // bottom.) Following resumes only when the reader comes back: moving down
    // into the band, or at the very bottom. A scroll that only compensated a
    // shift above the reader (no movement of theirs) changes nothing. A
    // historical search window cannot be considered pinned to the live tail
    // until the explicit latest reload succeeds.
    const pinned = !needsLatestReload && (pinnedRef.current
      ? settlingAtBottom || (distance < 80 && !(movingUp && distance > 1))
      : distance <= 1 || (movingDown && distance < 80));
    setFollowingTail(pinned, pinned ? 'reached-bottom' : person ? 'person-scroll' : 'scroll-without-input');
    setShowJump(distance > 240 || needsLatestReload);
    if (unreadChipVisible && !unreadChipDismissedRef.current) {
      const divider = el.querySelector<HTMLElement>('[data-unread-divider]');
      if (divider) {
        const sRect = el.getBoundingClientRect();
        const dRect = divider.getBoundingClientRect();
        if (dRect.bottom > sRect.top + 1) {
          unreadChipDismissedRef.current = true;
          setUnreadChipVisible(false);
        }
      }
    }
    // Only track an anchor while reading history; following needs none (the bottom
    // is free to grow). Re-capturing here keeps it current as the user scrolls.
    if (pinned) anchorRef.current = null;
    else captureAnchor();
    if (top > olderPrefetchBand(el)) setOlderLoadFailed(false);
    noteGeometry(el);
    if (movingUp) maybeLoadOlder();
  };

  // Upward input from the reader stops following the tail before its scroll
  // event arrives: with asynchronous scrolling the position can already have
  // moved when a commit lands, and following would write the reader back down.
  // Only when the transcript can scroll, so input that moves nothing never
  // leaves the tail.
  const leaveTailForUpwardInput = () => {
    const el = scrollRef.current;
    if (!el || !pinnedRef.current || el.scrollHeight <= el.clientHeight + 1) return;
    setFollowingTail(false, 'person-upward-input');
    captureAnchor();
    carryReader();
  };
  // What the reader opens (a Harness group, an activity chip) grows from where
  // they touched it: the row they touched holds still through the commit their
  // click causes. The first row on screen would hold instead, and the opened
  // content would be compensated out of view above it. The next scroll takes
  // the usual anchor again.
  // While the reader follows the tail, only opening or closing something (a
  // disclosure control, ``aria-expanded``) does this, and it leaves the tail:
  // they are reading what they opened, and the bottom must not pull it away. A
  // plain tap (selecting text, a link, copying) keeps following.
  const holdTouchedRow = (target: EventTarget) => {
    const content = contentRef.current;
    if (suppressAnchorRef.current || !content || !(target instanceof Node)) return;
    if (pinnedRef.current) {
      const element = target instanceof Element ? target : target.parentElement;
      const control = element?.closest('[aria-expanded]');
      if (!control || !content.contains(control)) return;
      const anchor = anchorForTouched(content.children as unknown as ArrayLike<HTMLElement>, target, content.getBoundingClientRect().top, content);
      if (!anchor) return;
      setFollowingTail(false, 'person-disclosure');
      anchorRef.current = anchor;
      return;
    }
    restoreScrollPosition();
    const anchor = anchorForTouched(content.children as unknown as ArrayLike<HTMLElement>, target, content.getBoundingClientRect().top, content);
    if (anchor) anchorRef.current = anchor;
  };
  // A touch that left the tail but never moved the transcript (a tap, or a drag
  // still inside the touch slop) returns to following when it ends.
  const settleTouch = () => {
    touchYRef.current = null;
    const el = scrollRef.current;
    if (!touchLeftTailRef.current || !el) return;
    touchLeftTailRef.current = false;
    if (!pinnedRef.current && !needsLatestReload && el.scrollHeight - el.scrollTop - el.clientHeight <= 1) {
      setFollowingTail(true, 'person-touch-end');
      anchorRef.current = null;
    }
  };

  // Open each session pinned to the latest message BEFORE the first paint
  // (instant, no animation) — switching from a scrolled-up chat or opening from
  // the inbox must never flash an old scrollTop or carry stale scroll/bounce
  // refs into the new conversation.
  useLayoutEffect(() => {
    if (lastSessionRef.current === session.id) return;
    lastSessionRef.current = session.id;
    beginOpenRecord(session.id, measureOpen);
    stopGlideToLatest();
    setFollowingTail(true, 'open');
    anchorRef.current = null;
    setShowJump(false);
    unreadChipDismissedRef.current = false;
    unreadChipEvaluatedForRef.current = null;
    setUnreadChipVisible(false);
    // Paging state belongs to the session that was open, not to the transcript:
    // the component stays mounted across a switch, so a load that failed in the
    // previous session would otherwise greet the next one with a retry line for
    // a page it never asked for, and hold its loader off with it.
    setOlderLoadFailed(false);
    loadInFlightRef.current = false;
    touchYRef.current = null;
    touchLeftTailRef.current = false;
    pagingGestureRef.current = null;
    bottomBounceRef.current = false;
    scrollingRef.current = false;
    takebackRef.current = null;
    pinWhenSettledRef.current = false;
    pendingWriteScrollEndRef.current = false;
    lastInputAtRef.current = Number.NEGATIVE_INFINITY;
    // Nothing the reader did on the previous chat is theirs on this one, and nothing is held for it.
    carriedRef.current = false;
    setHeldChips(null);
    personInputAtRef.current = Number.NEGATIVE_INFINITY;
    personScrollAtRef.current = Number.NEGATIVE_INFINITY;
    pointerHeldRef.current = 0;
    if (jumpTarget) noteOpenDeliberate();
    const el = scrollRef.current;
    openedAtRef.current = performance.now();
    geometryRef.current = { sh: el?.scrollHeight ?? 0, ch: el?.clientHeight ?? 0, changedAt: openedAtRef.current };
    lastScrollTopRef.current = el ? Math.max(0, el.scrollTop) : 0;
    if (!jumpTarget) {
      scrollToBottom();
      // If the scroller had no overflow yet at mount (e.g. hidden container or
      // unmeasured layout), re-check once on the next frame without making a
      // redundant write when already at the bottom.
      if (!el || el.scrollHeight <= el.clientHeight) {
        const id = requestAnimationFrame(() => {
          if (pinnedRef.current) scrollToBottom();
        });
        return () => cancelAnimationFrame(id);
      }
    }
    return undefined;
  }, [session.id, jumpTarget, measureOpen, pinnedRef, scrollToBottom, setFollowingTail, stopGlideToLatest]);
  useEffect(() => endOpenRecord, []);

  // Deep-link jump (P5): once ChatPage has put the target message into
  // ``messages`` (either it was already loaded or the around-window was fetched
  // and swapped in), scroll it to center and ack the jump. Keyed on
  // [jumpTarget, messages] so it fires after the window commits to the DOM; the
  // ``data-message-id`` lookup runs in the next frame so the row is laid out.
  // The suppression flag stops the iOS scroll-anchor from snapping back. We
  // unpin (we're jumping INTO history, not following the tail) and clear the
  // anchor so the ResizeObserver doesn't immediately re-pin/restore once the
  // suppression lifts.
  useEffect(() => {
    if (!jumpTarget) return;
    noteOpenDeliberate();
    stopGlideToLatest();
    const el = scrollRef.current;
    if (!el) return;
    // If the target is the newest loaded row AND we're genuinely at the live tail
    // (not a centered historical window), pin to the bottom and keep following
    // instead of centering+unpinning. The highlight still applies via
    // ``highlightedId``, independent of the scroll.
    if (!needsLatestReload && messages.length > 0 && messages[messages.length - 1]?.id === jumpTarget) {
      const rafTail = requestAnimationFrame(() => {
        scrollToBottom();
        onJumpHandled();
      });
      return () => cancelAnimationFrame(rafTail);
    }
    let raf2 = 0;
    suppressAnchorRef.current = true;
    anchorRef.current = null;
    const raf1 = requestAnimationFrame(() => {
      // Unpin with the scroll that actually leaves the tail, not a frame ahead
      // of it: until this runs the transcript has not moved anywhere.
      setFollowingTail(false, 'jump');
      const row = el.querySelector(`[data-message-id="${CSS.escape(jumpTarget)}"]`);
      if (row) {
        const before = el.scrollTop;
        row.scrollIntoView({ block: 'center' });
        noteOpenWrite('jump', el, before, el.scrollTop);
        lastScrollTopRef.current = Math.max(0, el.scrollTop);
        setShowJump(true); // not at the bottom anymore — offer the way back down
      }
      // Re-capture the anchor at the jumped-to position on the NEXT frame (after
      // the scroll lands), then lift suppression — so a later image/resize keeps
      // the jumped-to row stable via the normal anchor path instead of drifting.
      raf2 = requestAnimationFrame(() => {
        suppressAnchorRef.current = false;
        captureAnchor();
        onJumpHandled();
      });
    });
    return () => {
      cancelAnimationFrame(raf1);
      if (raf2) cancelAnimationFrame(raf2);
      suppressAnchorRef.current = false;
    };
  }, [
    jumpTarget,
    messages,
    needsLatestReload,
    captureAnchor,
    onJumpHandled,
    scrollToBottom,
    setFollowingTail,
    stopGlideToLatest,
  ]);

  const evaluateUnreadChip = useCallback(() => {
    const evalKey = unreadHydrated && unreadDividerMessageId && unreadJumpCount > 0 && !jumpTarget
      ? `${session.id}:${unreadDividerMessageId}`
      : null;
    if (!evalKey || unreadChipDismissedRef.current || unreadChipEvaluatedForRef.current === evalKey) return;
    const el = scrollRef.current;
    if (!el) return;
    const divider = el.querySelector<HTMLElement>('[data-unread-divider]');
    if (!divider) {
      // First unread lies outside the loaded tail window, so it sits above the viewport.
      unreadChipEvaluatedForRef.current = evalKey;
      setUnreadChipVisible(true);
      return;
    }
    const sRect = el.getBoundingClientRect();
    if (sRect.height <= 0) return;
    const dRect = divider.getBoundingClientRect();
    unreadChipEvaluatedForRef.current = evalKey;
    if (dRect.top < sRect.top - 1) {
      setUnreadChipVisible(true);
    } else {
      unreadChipDismissedRef.current = true;
      setUnreadChipVisible(false);
    }
  }, [jumpTarget, session.id, unreadDividerMessageId, unreadHydrated, unreadJumpCount]);

  const handleUnreadChipClick = useCallback(() => {
    unreadChipDismissedRef.current = true;
    setUnreadChipVisible(false);
    forgetWayBack();
    onJumpToUnread?.();
  }, [forgetWayBack, onJumpToUnread]);

  // Scroll the frozen unread divider to the top of the transcript viewport (~16px
  // breathing room) when the user taps the top-right unread jump chip.
  useEffect(() => {
    if (!unreadJumpTarget) return;
    noteOpenDeliberate();
    const el = scrollRef.current;
    if (!el) return;
    const hasTarget = Boolean(
      el.querySelector('[data-unread-divider]')
      || el.querySelector(`[data-message-id="${CSS.escape(unreadJumpTarget)}"]`),
    );
    if (!hasTarget) return;
    stopGlideToLatest();
    let raf2 = 0;
    suppressAnchorRef.current = true;
    anchorRef.current = null;
    const raf1 = requestAnimationFrame(() => {
      setFollowingTail(false, 'unread-jump');
      const target = el.querySelector<HTMLElement>('[data-unread-divider]')
        ?? el.querySelector<HTMLElement>(`[data-message-id="${CSS.escape(unreadJumpTarget)}"]`);
      if (target) {
        const sRect = el.getBoundingClientRect();
        const dRect = target.getBoundingClientRect();
        const nextTop = Math.max(0, el.scrollTop + (dRect.top - sRect.top) - 16);
        noteOpenWrite('unread-jump', el, el.scrollTop, nextTop);
        el.scrollTop = nextTop;
        lastWriteAtRef.current = performance.now();
        pendingWriteScrollEndRef.current = true;
        lastScrollTopRef.current = Math.max(0, el.scrollTop);
        const distance = el.scrollHeight - el.scrollTop - el.clientHeight;
        setShowJump(distance > 240 || needsLatestReloadRef.current);
      }
      raf2 = requestAnimationFrame(() => {
        suppressAnchorRef.current = false;
        captureAnchor();
        onUnreadJumpHandled?.();
      });
    });
    return () => {
      cancelAnimationFrame(raf1);
      if (raf2) cancelAnimationFrame(raf2);
      suppressAnchorRef.current = false;
    };
  }, [
    unreadJumpTarget,
    messages,
    captureAnchor,
    onUnreadJumpHandled,
    setFollowingTail,
    stopGlideToLatest,
  ]);


  // Scroll the active in-conversation Find match into center view ONLY on an explicit
  // navigation request (query change / step / around-load) or when a previously unloaded
  // target row just entered `messages` — never on unrelated live updates while reading.
  const activeFindOccurrence = find?.activeMatch?.occurrenceInMessage ?? null;
  const findScrollNonce = find?.scrollNonce ?? 0;
  const activeFindRowLoaded = Boolean(activeFindMessageId && messageById.has(activeFindMessageId));
  const lastFindScrollRef = useRef<{
    nonce: number;
    messageId: string | null;
    occurrence: number | null;
    completed: boolean;
  }>({ nonce: 0, messageId: null, occurrence: null, completed: true });

  useEffect(() => {
    const prev = lastFindScrollRef.current;
    if (!activeFindMessageId) {
      lastFindScrollRef.current = { nonce: findScrollNonce, messageId: null, occurrence: null, completed: true };
      return;
    }
    const isNewRequest =
      prev.nonce !== findScrollNonce ||
      prev.messageId !== activeFindMessageId ||
      prev.occurrence !== activeFindOccurrence;
    if (!isNewRequest && prev.completed) return;

    if (!activeFindRowLoaded) {
      lastFindScrollRef.current = {
        nonce: findScrollNonce,
        messageId: activeFindMessageId,
        occurrence: activeFindOccurrence,
        completed: false,
      };
      return;
    }

    const el = scrollRef.current;
    if (!el) return;
    lastFindScrollRef.current = {
      nonce: findScrollNonce,
      messageId: activeFindMessageId,
      occurrence: activeFindOccurrence,
      completed: true,
    };
    stopGlideToLatest();
    let raf2 = 0;
    suppressAnchorRef.current = true;
    anchorRef.current = null;
    const raf1 = requestAnimationFrame(() => {
      const row = el.querySelector<HTMLElement>(`[data-message-id="${CSS.escape(activeFindMessageId)}"]`);
      const mark = row?.querySelector<HTMLElement>('mark[data-chat-find-mark="active"]');
      const target = mark ?? row;
      if (target) {
        setFollowingTail(false, 'find');
        noteOpenDeliberate();
        const before = el.scrollTop;
        target.scrollIntoView({ block: 'center' });
        noteOpenWrite('find', el, before, el.scrollTop);
        lastScrollTopRef.current = Math.max(0, el.scrollTop);
        const distance = el.scrollHeight - el.scrollTop - el.clientHeight;
        setShowJump(distance > 240 || needsLatestReloadRef.current);
      }
      raf2 = requestAnimationFrame(() => {
        suppressAnchorRef.current = false;
        captureAnchor();
      });
    });
    return () => {
      cancelAnimationFrame(raf1);
      if (raf2) cancelAnimationFrame(raf2);
      suppressAnchorRef.current = false;
    };
  }, [
    activeFindMessageId,
    activeFindOccurrence,
    activeFindRowLoaded,
    findScrollNonce,
    captureAnchor,
    setFollowingTail,
    stopGlideToLatest,
  ]);

  // A group closed from its trailing control (or anywhere below its head) took
  // the anchored row with it, so the restore below has nothing to hold. Bring
  // the head back to the top of the viewport and anchor to it instead. Runs
  // before the restore, which then finds an anchor that is still connected.
  useLayoutEffect(() => {
    const key = revealHarnessGroupRef.current;
    if (!key) return;
    revealHarnessGroupRef.current = null;
    const el = scrollRef.current;
    const head = contentRef.current?.querySelector<HTMLElement>(`[data-harness-group="${CSS.escape(key)}"]`);
    if (!el || !head || pinnedRef.current) return;
    const offset = head.getBoundingClientRect().top - el.getBoundingClientRect().top;
    if (offset < 0) {
      const before = el.scrollTop;
      el.scrollTop += offset;
      noteOpenWrite('reveal', el, before, el.scrollTop);
      lastScrollTopRef.current = Math.max(0, el.scrollTop);
    }
    captureAnchor();
  });

  // Scope BeforeCommit + scroll/motion layout effects to commits that can
  // actually mutate the transcript column (`contentRef`). Floating chrome-only
  // state flips (`showJump`, `unreadChipVisible`, `unreadJumpCount`, `findOverlay`)
  // leave the column untouched and skip forced-sync layout reads & motion passes.
  const hasResetConversation = Boolean(onResetConversation);
  const hasFailureRetry = Boolean(onFailureRetry);
  const hasQuotaContinuationSettled = Boolean(onQuotaContinuationSettled);
  const hasQuickReply = Boolean(onQuickReply);
  const contentCommitToken = useMemo(
    () => ({}),
    // eslint-disable-next-line react-hooks/exhaustive-deps -- Intentional token invalidation whenever any column-content dependency changes.
    [
      session.id,
      messages,
      transcriptItems,
      openGroupIds,
      openRowIds,
      openNoticeGroupIds,
      skeleton,
      rowHandover,
      hasOlder,
      loadingOlder,
      historyGap,
      olderLoadFailed,
      historyOverflows,
      empty,
      working,
      showThinking,
      showActivityCard,
      activity,
      unreadDividerMessageId,
      unreadHydrated,
      showHarnessMessages,
      jumpTarget,
      unreadJumpTarget,
      highlightedId,
      messageFontSize,
      find?.query,
      find?.activeMatch,
      find?.matchedMessageIds,
      provisionRequestsByMessage,
      footer,
      readOnly,
      pendingIds,
      sendingIds,
      seenLater,
      recovery.active,
      recovery.label,
      sentRowFollow,
      needsLatestReload,
      isForkedSession,
      forkSourceSessionId,
      forkSourceSessionTitle,
      hasResetConversation,
      hasFailureRetry,
      hasQuotaContinuationSettled,
      hasQuickReply,
      instanceKind,
    ],
  );

  // Prepending and trimming can leave the total height unchanged. Restore after
  // every column-content DOM commit, before paint or a queued scroll can capture
  // a different row. This also covers the loading slot being inserted or removed.
  //
  // While the reader follows the tail, the pin comes first: the conversation's
  // glide (below) is measured to where the pin puts the rows. While they read,
  // the hold on their anchor comes after the motion has taken on what it shows
  // as movement in this commit (a disclosure's rows below sliding as its steps
  // land: lib/layoutBox), so it makes up only the rest and never writes a
  // position the motion is already drawing its way to.
  useLayoutEffect(() => {
    if (pinnedRef.current) restoreScrollPosition();
  }, [contentCommitToken, pinnedRef, restoreScrollPosition]);

  // Evaluate once per visit after the initial pin-to-bottom has settled: show
  // the top-right jump chip only if the unread divider sits above the viewport.
  useLayoutEffect(() => {
    evaluateUnreadChip();
  }, [evaluateUnreadChip, messages]);

  // What came in live enters (a sent message from the composer's edge, a reply
  // in place), the conversation gliding up to meet it. Not while a deep link
  // jumps or a skeleton hands over, which bring their own.
  const { afterCommit } = motion;
  const motionStill = Boolean(jumpTarget) || Boolean(unreadJumpTarget) || skeleton || rowHandover !== undefined;
  useLayoutEffect(() => {
    afterCommit(isLiveMessage, motionStill, isLiveRevision);
  }, [contentCommitToken, afterCommit, isLiveMessage, motionStill, isLiveRevision]);

  useLayoutEffect(() => {
    if (!pinnedRef.current) restoreScrollPosition();
  }, [contentCommitToken, pinnedRef, restoreScrollPosition]);

  // One upward gesture asks for one page, but a page that landed above the
  // reader is reading progress: the same gesture (a long fling) may ask for the
  // next one once it has carried the reader back into the prefetch band. A page
  // that added nothing re-arms nothing.
  const firstMessageIdRef = useRef(messages[0]?.id);
  useLayoutEffect(() => {
    const previous = firstMessageIdRef.current;
    firstMessageIdRef.current = messages[0]?.id;
    const gesture = pagingGestureRef.current;
    if (!gesture?.consumed || previous === undefined || previous === messages[0]?.id) return;
    if (messages.findIndex((message) => message.id === previous) > 0) gesture.consumed = false;
  }, [messages]);

  // Images and viewport changes can resize outside a React commit.
  useEffect(() => {
    const el = scrollRef.current;
    const content = contentRef.current;
    if (!el || !content) return;
    const ro = new ResizeObserver(() => {
      // Overflow is a comparison between the two boxes, so BOTH are observed: the
      // content grows as pages load, and the viewport shrinks under a composer that
      // has expanded, an on-screen keyboard, or a resized window. Recomputed ahead
      // of the anchor branches below so no early return can leave it stale.
      setHistoryOverflows(el.clientHeight === 0 ? null : el.scrollHeight > el.clientHeight + 1);
      noteOpenResize(el);
      noteGeometry(el);
      restoreScrollPosition();
      evaluateUnreadChip();
    });
    ro.observe(content);
    // The viewport shrinking under the reader is a resize too: pin-to-bottom has to
    // re-pin and the anchor has to hold, exactly as when the content itself grew.
    ro.observe(el);
    return () => ro.disconnect();
  }, [empty, evaluateUnreadChip, noteGeometry, restoreScrollPosition]);

  if (empty) {
    // Even with no transcript-visible messages, a session can have pending vault requests —
    // render the footer (cards + observer) below the empty state so they aren't invisible.
    const emptyBody =
      isForkedSession && forkSourceSessionId ? (
        <>
          <div className="mx-auto flex w-full max-w-[1080px] flex-col gap-3">{forkSourceBanner}</div>
          <div className="flex flex-1 flex-col items-center justify-center gap-3 px-6 text-center text-muted">
            <GitFork className="size-8 opacity-70" />
            <div className="max-w-[360px] text-[13px] font-semibold text-foreground">{t('chat.forkedEmptyTitle')}</div>
            <div className="max-w-[440px] text-[12px] leading-relaxed">{t('chat.forkedEmptyBody')}</div>
          </div>
        </>
      ) : conversationBot ? (
        <BotConversationEmpty
          name={botDisplayName(conversationBot)}
          avatar={conversationBot.avatar}
          role={conversationBot.builtin ? '' : conversationBot.role}
        />
      ) : (
        <div className="flex flex-1 flex-col items-center justify-center gap-3 px-6 text-center text-muted">
          <MessageSquare className="size-8 opacity-60" />
          <div className="text-[13px]">{t('chat.transcriptEmpty')}</div>
        </div>
      );
    return (
      <div className="relative flex min-h-0 flex-1 flex-col">
        {findOverlay}
        <div
          ref={setScrollNode}
          className="flex min-h-0 flex-1 flex-col overflow-y-auto px-4 py-5 [overflow-anchor:none] md:px-8"
        >
          {emptyBody}
          {footer ? <div className="mx-auto mt-3 w-full max-w-[1080px] shrink-0">{footer}</div> : null}
        </div>
      </div>
    );
  }
  return (
    <div className="relative flex min-h-0 flex-1 flex-col">
      {findOverlay}
      <BeforeCommit onBefore={motion.capture} token={contentCommitToken} />
      <SelectionQuoteToolbar
        containerRef={scrollRef}
        // Write actions are omitted when read-only; Copy, Select all, and 收藏 remain for every reader.
        onReact={!readOnly && react ? (from, emoji, picked) => {
          const message = messageById.get(from);
          if (!canBeQuoted(message)) return;
          // On these words of a partner's message. His own keep it as a whole.
          const words = message.author === 'agent' ? picked : null;
          if (emoji) react(message, emoji, words);
          else setPickEmojiFor({ id: from, words });
        } : undefined}
        onQuote={!readOnly && selectionActions.quote ? (words, from) => onQuoteSelection(words, from ? messageById.get(from) : undefined) : undefined}
        // Forking needs a bound native session (mirrors the sidebar's fork gate).
        onAskInNew={!readOnly && selectionActions.askInNew ? onAskInNewSession : undefined}
        newTopic={Boolean(conversationBot)}
        todoPlace={todoPlace}
        messageById={messageById}
      />
      <MessageActions
        scrollRef={scrollRef}
        messageById={messageById}
        pickFor={pickEmojiFor}
        onPickFor={setPickEmojiFor}
        onQuote={!readOnly ? onQuoteMessage : undefined}
        onReact={react}
        onTakeBack={readOnly ? undefined : onTakeBack}
        aloud={!readOnly}
        todoPlace={todoPlace}
      />
      <div
        ref={setScrollNode}
        data-testid="chat-transcript"
        tabIndex={0}
        onScroll={handleScroll}
        onLoadCapture={(event) => {
          if (pinnedRef.current && event.target instanceof HTMLImageElement) restoreScrollPosition();
        }}
        onScrollEnd={() => {
          if (pendingWriteScrollEndRef.current && performance.now() - lastWriteAtRef.current < SCROLLEND_AFTER_WRITE_MS) {
            pendingWriteScrollEndRef.current = false;
            return;
          }
          scrollingRef.current = false;
          bottomBounceRef.current = false;
        }}
        onClickCapture={(event) => {
          holdTouchedRow(event.target);
          motion.noteDisclosure(event.target);
        }}
        onPointerDown={(event) => {
          lastInputAtRef.current = performance.now();
          if (event.button === 0) pointerHeldRef.current = performance.now();
          notePersonInput();
          stopGlideToLatest();
          pagingGestureRef.current = { kind: 'pointer', consumed: false, at: 0 };
        }}
        onWheel={(event) => {
          lastInputAtRef.current = performance.now();
          notePersonInput();
          stopGlideToLatest();
          if (event.defaultPrevented || event.ctrlKey) return;
          const at = performance.now();
          const gesture = pagingGestureRef.current;
          if (gesture?.kind !== 'wheel' || at - gesture.at > PAGING_WHEEL_IDLE_MS) {
            pagingGestureRef.current = { kind: 'wheel', consumed: false, at };
          } else {
            gesture.at = at;
          }
          if (event.deltaY < 0 && Math.abs(event.deltaY) > Math.abs(event.deltaX)
            && transcriptOwnsUpwardInput(event.target, event.currentTarget)) {
            leaveTailForUpwardInput();
            maybeLoadOlder();
          }
        }}
        onTouchStart={(event) => {
          touchYRef.current = event.touches.length === 1 ? event.touches[0].clientY : null;
          touchLeftTailRef.current = false;
          pagingGestureRef.current = { kind: 'touch', consumed: event.touches.length !== 1, at: 0 };
        }}
        onTouchMove={(event) => {
          personInputAtRef.current = performance.now();
          const y = event.touches.length === 1 ? event.touches[0].clientY : null;
          const previousY = touchYRef.current;
          touchYRef.current = y;
          if (y === null && pagingGestureRef.current) pagingGestureRef.current.consumed = true;
          if (!event.defaultPrevented && y !== null && previousY !== null && y > previousY
            && transcriptOwnsUpwardInput(event.target, event.currentTarget)) {
            if (pinnedRef.current) {
              leaveTailForUpwardInput();
              touchLeftTailRef.current = !pinnedRef.current;
            }
            maybeLoadOlder();
          }
        }}
        // Keep the consumed gesture through momentum scrolls after release.
        // Only the next pointer, touch, wheel burst or key press re-arms it.
        onTouchEnd={settleTouch}
        onTouchCancel={settleTouch}
        onKeyDown={(event) => {
          lastInputAtRef.current = performance.now();
          notePersonInput();
          stopGlideToLatest();
          if (!event.repeat) pagingGestureRef.current = { kind: 'keyboard', consumed: false, at: 0 };
          if (event.defaultPrevented || !transcriptOwnsUpwardInput(event.target, event.currentTarget)) return;
          if (event.key === 'ArrowUp' || event.key === 'PageUp' || event.key === 'Home' || (event.key === ' ' && event.shiftKey)) {
            leaveTailForUpwardInput();
            maybeLoadOlder();
          }
        }}
        className="min-h-0 flex-1 overflow-y-auto px-4 [overflow-anchor:none] md:px-8"
      >
        {/* The conversation glides inside a box that clips it, so a glide's offset
            never adds to what the transcript can scroll: the anchor and
            follow-tail see the layout they would without any motion, and rows
            rise into view from the composer's edge. */}
        <div className="flex min-h-full flex-col overflow-y-clip py-5">
        <div
          ref={contentRef}
          className={clsx(
            'relative mx-auto flex w-full max-w-[1080px] flex-col gap-3',
            // Above a known newest message, the skeleton and that message sit at
            // the bottom, where the loaded conversation will be read from.
            skeleton && transcriptItems.length > 0 && 'flex-1 justify-end',
          )}
        >
          {organizationNotice}
          {forkSourceBanner}
          {/* One slot at the head of the history for every way paging can end, so
              each outcome resolves in place instead of the top twitching: still
              loading, failed (and retryable), or nothing older left. */}
          {loadingOlder ? (
            // The page above is on its way: one thin block in the slot's own
            // height, so nothing moves when the rows land.
            <div
              role="status"
              aria-label={t('chat.loadingOlder')}
              className="flex h-8 items-center justify-center"
            >
              <Skeleton className="h-1.5 w-24 animate-skeleton-reveal motion-reduce:animate-none" />
            </div>
          ) : olderLoadFailed ? (
            // Where saved history ends offline is a gap, not a failure (D4).
            historyGap ? <HistoryGapMarker onRetry={runLoadOlder} /> : (
              <button
                type="button"
                onClick={runLoadOlder}
                className="flex h-8 items-center justify-center text-[12px] text-muted hover:text-foreground"
              >
                {t('chat.olderLoadFailed')}
              </button>
            )
          ) : atHistoryStart ? (
            <div className="flex h-8 items-center justify-center text-[12px] text-muted">
              {t('chat.noEarlierMessages')}
            </div>
          ) : hasOlder ? (
            // Held while older history exists, so a load that starts mid-scroll
            // moves nothing and needs no compensating write.
            <div aria-hidden className="h-8" />
          ) : null}
          {/* The part of the transcript still to come, above what is known of it. */}
          {skeleton && <TranscriptSkeleton older={transcriptItems.length > 0} />}
          {/* Degenerate null-anchor groups render at the TOP (never the tail). */}
          {activity?.enabled && activity.topGroups.map((group) => renderActivityChip(group))}
          {(() => {
            const rendered: React.ReactNode[] = [];
            for (const item of transcriptItems) {
              if (item.kind === 'harnessGroup') {
                const memberIds = item.members.map(({ message }) => message.id);
                const open = memberIds.some((id) => openGroupIds.has(id) || id === jumpTarget || id === unreadJumpTarget);
                const hasCollapsedUnread = !open && Boolean(unreadDividerMessageId && memberIds.includes(unreadDividerMessageId));
                const key = harnessGroupKeys.get(memberIds[0]) ?? memberIds[0];
                const toggle = () => {
                  if (!open) {
                    setGroupIdsOpen(memberIds, true);
                    return;
                  }
                  // Closing the group closes its rows too, so none holds it open.
                  setGroupIdsOpen(memberIds, false);
                  setRowIdsOpen(memberIds, false);
                  revealHarnessGroupRef.current = key;
                };
                if (hasCollapsedUnread) rendered.push(<UnreadDivider key={`unread-divider:${key}`} />);
                rendered.push(
                  <HarnessGroupItem
                    key={key}
                    groupKey={key}
                    members={item.members}
                    open={open}
                    onToggle={toggle}
                    renderRow={(msg, idx) => renderTranscriptRow(msg, idx, { disableOffload: true })}
                  />,
                );
                continue;
              }
              if (item.kind === 'noticeGroup') {
                const memberIds = item.members.map(({ message }) => message.id);
                const earlier = item.members.slice(0, -1);
                const latest = item.members[item.members.length - 1];
                const open = memberIds.some((id) => openNoticeGroupIds.has(id) || id === unreadDividerMessageId || id === unreadJumpTarget);
                const key = noticeGroupKeys.get(memberIds[0]) ?? `notice-group:${memberIds[0]}`;
                const toggle = () => setNoticeGroupIdsOpen(memberIds, !open);
                // Keep any Activity chip anchored before the run's first notice visible
                // even while the earlier notices are folded, so collapsing notices never
                // hides access to that turn's execution process.
                const leadingBefore = activity?.enabled
                  ? activity.beforeAnchor.get(earlier[0].message.id)
                  : undefined;
                const dividerBeforeLeading = unreadDividerMessageId === earlier[0].message.id;
                if (dividerBeforeLeading) rendered.push(<UnreadDivider key={`unread-divider:${key}`} />);
                if (leadingBefore) {
                  for (const group of leadingBefore) rendered.push(renderActivityChip(group));
                }
                if (open) {
                  for (let idx = 0; idx < earlier.length; idx += 1) {
                    const { message, index } = earlier[idx];
                    rendered.push(
                      <Fragment key={transcriptRowKey(message)}>
                        {renderTranscriptRow(message, index, {
                          omitBeforeActivity: idx === 0,
                          omitUnreadDivider: idx === 0 && dividerBeforeLeading,
                        })}
                      </Fragment>,
                    );
                  }
                }
                rendered.push(
                  <NoticeFoldBar
                    key={key}
                    groupKey={key}
                    count={earlier.length}
                    memberIds={memberIds}
                    open={open}
                    onToggle={toggle}
                  />,
                  <Fragment key={transcriptRowKey(latest.message)}>
                    {renderTranscriptRow(latest.message, latest.index)}
                  </Fragment>,
                );
                continue;
              }
              // Keyed so a sent row keeps its element from pending to the server's row.
              rendered.push(
                <Fragment key={transcriptRowKey(item.message)}>
                  {renderTranscriptRow(item.message, item.index)}
                </Fragment>,
              );
            }
            return rendered;
          })()}
          {/* The transcript TAIL is reserved exclusively for the live running card
              (or the ThinkingBubble fallback) — never a settled/interrupted chip. */}
          {showActivityCard && activity ? (
            <ActivityCard
              key="activity-live"
              onDepart={motion.depart}
              rows={activity.liveRows}
              startedAtMs={activity.liveStartedAt}
              expanded={activity.cardExpanded}
              onToggleExpanded={activity.onToggleCard}
              showToolCalls={activity.showToolCalls}
              onToggleTools={activity.onToggleTools}
              onDisableActivity={activity.onDisable}
              statusLabel={recovery.label}
            />
          ) : showThinking ? (
            <ThinkingBubble
              session={session}
              agentDisplayName={agentDisplayName}
              agentBackend={agentBackend}
              onShowActivity={!activity?.enabled ? activity?.onEnable : undefined}
              statusLabel={recovery.label}
              onDepart={motion.depart}
            />
          ) : null}
          {footer}
        </div>
        </div>
      </div>
      {/* Jump-to-unread: appears at top-right only when the visit's unread divider
          opens above the viewport. Dismissed on tap or once the divider scrolls in. */}
      {unreadChipVisible && unreadJumpCount > 0 && !findOverlay && (
        <UnreadJumpChip
          count={unreadJumpCount}
          loading={unreadJumpLoading}
          onClick={handleUnreadChipClick}
        />
      )}
      {quoteJump.back && (
        <Button
          type="button"
          variant="secondary"
          size="icon"
          onClick={quoteJump.back}
          aria-label={t('chat.quote.back')}
          // Left of the way to the latest, whether that one stands there or not.
          className="motion-pop-in absolute bottom-3 left-1/2 size-9 -translate-x-[calc(50%+2.75rem)] rounded-full bg-popover shadow-elevation-2 hover:bg-popover active:bg-popover"
        >
          <Undo2 className="size-4" />
        </Button>
      )}
      {/* Jump-to-latest: appears after scrolling up a clear distance, returns to
          the bottom on click. Centered just above the compose bar. */}
      {showJump && (
        <Button
          type="button"
          variant="secondary"
          size="icon"
          onClick={jumpToLatest}
          aria-label={t('chat.scrollToBottom')}
          // Floating over the transcript, so opaque, at level 2 (ui/design: system/elevation/scale).
          className="motion-pop-in absolute bottom-3 left-1/2 size-9 -translate-x-1/2 rounded-full bg-popover shadow-elevation-2 hover:bg-popover active:bg-popover"
        >
          <ChevronDown className="size-4" />
        </Button>
      )}
    </div>
  );
});
