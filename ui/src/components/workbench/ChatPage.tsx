import { useLiveActivityObservation } from '../../lib/useLiveActivityObservation';
import { HealthRequestCard } from '../health/HealthRequest';
import { readHealthRequest } from '../../lib/healthRequests';
import { isNativeAppWindow } from '../../lib/desktopShell';
import { useWindowManager } from '../../context/WindowManagerContext';
import { useAppLaunch } from '../../apps/useAppLaunch';
import { desktopDragRegion } from '../../lib/desktopShell';
import { createPortal } from 'react-dom';
import { useDesktopWindowChrome } from '../../context/DesktopWindowChromeContext';
import { Fragment, forwardRef, memo, useCallback, useContext, useEffect, useImperativeHandle, useLayoutEffect, useMemo, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Link, Navigate, useLocation, useNavigate, useParams, useSearchParams } from 'react-router-dom';
import { Activity, ArrowLeft, ArrowRight, ArrowUpRight, Bell, Bot, ChevronDown, ChevronRight, Clock, Eye, EyeOff, GitFork, Image as ImageIcon, Info, Loader2, MapPin, MessageSquare, MessageSquarePlus, MessageSquareQuote, Pencil, Search, Terminal, Undo2, UploadCloud, X } from 'lucide-react';
import type { LucideIcon } from 'lucide-react';
import type { TFunction } from 'i18next';
import clsx from 'clsx';

import { useApi } from '../../context/ApiContext';
import { parseServerLocalizedRejection, selectApiErrorFields } from '../../context/apiErrorParse';
import { useToast } from '../../context/ToastContext';
import { useWorkbenchInbox } from '../../context/WorkbenchInboxContext';
import { WorkbenchProjectsContext } from '../../context/WorkbenchProjectsContext';
import { useInstanceAuthorization } from '../../context/InstanceAuthorizationContext';
import { useBots } from '../../context/BotsContext';
import { conversationDetails, isBotSessionId, isSelectableAgent, liveBotAgentNames, type BotAvatar as BotAvatarSpec } from '../../lib/bots';
import { BotAvatar } from '../ui/bot-avatar';
import { BotConversationTitle } from './bots/BotSwitch';
import { VoiceMark } from '../voice/VoiceMark';
import type { VoiceTarget } from '../voice/VoiceCard';
import { isVoiceMessage } from '../../lib/voiceMessage';
import { useRegisterComposerTarget, type ComposeTarget, type ComposerInsertTarget } from '../../context/ComposerBridgeContext';
import { composeReady } from './composeReady';
import type { SessionActivityItemKind, SessionActivityState, SessionRuntimeState, VaultRequest, VibeAgentBrief, WorkbenchMessage, WorkbenchSession } from '../../context/ApiContext';
import { isNativeShell, nativeDirectPageHidden } from '../../lib/native';
import { isIosDevice } from '../../lib/platform';
import { apiFetch } from '../../lib/apiFetch';
import { readChatViewMode, writeChatViewMode } from '../../lib/chatViewMemory';
import { normalizeChatMessageFontSize } from '../../lib/chatDisplay';
import { setConfigField } from '../../lib/configMutations';
import { refreshFastModels } from '../../lib/modelLabelMemory';
import { annotationStandIn, annotationTitleKey, readAnnotationView } from '../../lib/annotationView';
import { isAgentActivityBoundaryMessage, isConversationResetNotice, isMidTurnReplyMessage, isNotifyMessageType, isRetriedFailureNotice, isRetryableFailureNotice, isTerminalAgentMessage, offersContinueOnVibey, isTranscriptMessage, shouldRefreshAgentActivityForMessage } from '../../lib/chatMessageTypes';
import { chatRowKind, drawsEmptyBodyPlaceholder, isAgentAuthored } from '../../lib/chatRowKind';
import { useIosKeyboardInset } from '../../lib/useIosKeyboardInset';
import { dismissSoftKeyboard } from '../../lib/softKeyboard';
import { isProxyMediaUrl } from '../../lib/mediaProxy';
import { readMessageAttachments } from '../../lib/messageAttachments';
import {
  isVaultApprovalRequest,
  placeVaultProvisionRequests,
} from '../../lib/vaultRequestPlacement';
import { editorPath, type ShowPageLinkInfo } from '../../lib/showPageLinks';
import {
  showPageHeaderAccess,
  showPageRestoreAccessDecision,
  type ShowPageAccess,
  type ShowPageAccessProbe,
} from '../../lib/showPageAccess';
import { showPageEmbeddedPath, showPagePrivatePath } from '../../apps/showPageAvatar';
import { downloadFile, fileMeta } from '../../lib/filesApi';
import { isEditableFile, isEditableMeta, previewOverlayKind } from '../../lib/filePreview';
import { recentPathLabel } from '../../lib/editorRecents';
import type { LocalFileLinkTarget } from '../../lib/localFileLinks';
import { formatLocalClockTime, formatLocalDateTime, formatRelativeTime } from '../../lib/relativeTime';
import { canMarkConversationRead, usePageActive, usePagePresented } from '../../lib/pageActivity';
import { useRouteSurfaceActive, useRouteSurfaceWindowEvent } from '../../lib/routeSurfaceActivity';
import { isDesktopViewport, useIsDesktop } from '../../lib/useIsDesktop';
import { resultFooterParts } from '../../lib/resultFooter';
import { loadVoiceContext, voiceContextFromMessages, type VoiceContextSource } from '../../lib/voiceContext';
import {
  activityItemKind,
  activityKindI18nKey,
  activityReturnI18nKey,
  harnessNavPath,
  isQueuedRun,
  resolveActivityLabel,
  sortBackgroundActivities,
} from '../../lib/backgroundActivity';
import {
  chatTriggerLink,
  harnessChipLabelKey,
  isVaultCallback,
  needsHarnessProvenanceReconcile,
  turnCarryLabelKey,
  vaultCallbackStatusKey,
} from '../../lib/chatTrigger';
import { AnnotationMessage } from './AnnotationMessage';
import { FailureDetails } from './FailureDetails';
import { FailureRetry, type FailureRetryOptions } from './FailureRetry';
import { FailureResetConversation } from './FailureResetConversation';
import { ResetConversationDialog } from './ResetConversationDialog';
import { isBotResetSupported, latestResettableFailureIndex, requestResetConversation, resetConversationErrorKey } from '../../lib/botReset';
import { WorkspaceNoticeActions } from './WorkspaceNoticeActions';
import { workspaceNoticeSource } from '../../lib/workspaceNoticeSource';
import { requestFailureRetry, retryAdmitted } from '../../lib/failureRetryRequest';
import { FailureNextStep } from './FailureNextStep';
import { settingsOverlayContinuationState } from '../../lib/settingsOverlay';
import { MODEL_HUB_SETTINGS_PATH } from '../settings/models/modelHubRoutes';
import { AGENT_BUBBLE, SYSTEM_BUBBLE, USER_BUBBLE } from './chatBubble';
import { RoleAvatar } from './RoleAvatar';
import { HARNESS_GROUP_RAIL, HarnessGroup, HarnessGroupCollapse } from './HarnessGroup';
import { groupHarnessRuns, stableHarnessGroupKeys } from '../../lib/harnessGroups';
import { NoticeFoldBar } from './NoticeFoldBar';
import { findFoldedNoticeId, groupNoticeRuns, stableNoticeGroupKeys } from '../../lib/noticeGroups';
import { SenderHead } from './SenderHead';
import { useFileDrop } from '../../lib/useFileDrop';
import { quoteText } from '../../lib/quoteText';
import {
  isTranscriptWindowDisjoint,
  mergeById,
  insertMessageOrdered,
  reconcileWorkbenchClaimedDeliveries,
} from '../../lib/transcriptOrder';
import { prefersReducedMotion } from '../../lib/motion';
import { anchorForTouched, pickScrollAnchor, resolveScrollAnchor, topInContent, type ScrollAnchor } from '../../lib/transcriptScrollAnchor';
import { BeforeCommit, HEAD_ATTRIBUTE, ITEM_KEY_ATTRIBUTE, registerRevealNode, REVEAL_ATTRIBUTE, SIDE_ATTRIBUTE, useTranscriptMotion, WORKING_ATTRIBUTE, type DepartureKind } from '../../lib/transcriptMotion';
import { isMessageRowOffloadEligible, TAIL_KEEP_MOUNTED_COUNT, useTranscriptRowOffload } from './useTranscriptRowOffload';
import { useLatestRef } from '../../lib/useLatestRef';
import { useDisclosure } from '../../lib/motion';
import { AgentRoutePicker } from './AgentRoutePicker';
import type { MentionSearchResult } from './MentionEditor';
import {
  archiveSessionShortcutLabel,
  findInChatShortcutLabel,
  isArchiveSessionChord,
  isArchiveSessionKeydown,
} from './chatShortcuts';
import { ChatFindBar, ChatFindLoadingPill } from './ChatFindBar';
import { UnreadDivider, UnreadJumpChip } from './ChatUnreadIndicator';
import {
  loadRestoredLatestWindow,
  useChatFind,
  type ReloadLatestWindowOptions,
} from './useChatFind';
import {
  CHAT_FIND_ACTIVE_MARK_CLASS,
  CHAT_FIND_PASSIVE_MARK_CLASS,
  splitTextForFind,
  type ActiveFindMatch,
} from '../../lib/chatFind';
import { bindFrameChord } from '../apps/windowChords';
import {
  ChatSessionActionMenu,
  type SessionActionDescriptor,
} from './sessionActions';
import { useSessionActions } from './useSessionActions';
import { ShowPageShareControl } from './ShowPageShareControl';
import { ShowPageAnnotateControl } from './ShowPageAnnotateControl';
import { ShowPageLaunchControl } from './ShowPageLaunchControl';
import { useShowPageAnnotation, type AnnotationBridge } from './useShowPageAnnotation';
import { SelectionQuoteToolbar } from './SelectionQuoteToolbar';
import {
  isSessionArchivedConflict,
  isSessionArchivedError,
  isSessionReadOnly,
  isShowPageActive,
  markSessionArchived,
  sessionReadOnlyReason,
  showPageControlActions,
  transcriptSelectionActions,
  type SessionReadOnlyReason,
} from './sessionArchived';
import {
  bySessionWriteGroup,
  commitSessionRowWrite,
  createSessionRowRefreshGate,
  mergeSessionPatchWrites,
  recordSessionRowWrite,
  releaseSessionRowWrite,
  sessionPatchWriteStandsAlone,
  sessionRowWithBootstrapFallback,
  useChatSessionRow,
  type SessionPatchWrite as SharedSessionPatchWrite,
  type SessionWriteGroup,
} from './sessionRowRefresh';
import { chatSessionViewState } from './chatSessionViewState';
import { useChatSnapshot } from './useChatSnapshot';
import { latestFromInboxRow, listedSession, sessionFromList, type ChatListSeed } from './chatListSeed';
import { ChatPageSkeleton, TranscriptSkeleton } from './ChatTranscriptSkeleton';
import { Skeleton } from '../ui/skeleton';
import { useSkeletonHandover } from '../ui/skeleton-handover';
import {
  clientMessageIdOf,
  clientMessageMetadata,
  newClientMessageId,
  STEERING_STATES,
  type PendingSendPlace,
  transcriptRowKey,
  usePendingSends,
} from './usePendingSends';
import type { ChatSnapshot } from '../../lib/chatSnapshots';
import {
  claimUnacknowledgedSends,
  forgetUnacknowledgedSend,
  rememberSend,
  settleSend,
  unacknowledgedSends,
  type UnacknowledgedSend,
} from '../../lib/unacknowledgedSends';
import { InstallHint } from '../InstallHint';
import { Badge } from '../ui/badge';
import { Button } from '../ui/button';
import { ChatImage } from '../ui/chat-image';
import { FileCard } from '../ui/file-card';
import { AttachmentDownloadAnchor } from '../ui/attachment-downloads';
import { ImageViewerProvider } from '../ui/image-viewer';
import { FileViewerProvider } from '../ui/file-viewer';
import { MediaSessionContext } from '../ui/media-session-context';
import { ChatOfflineNotice, HistoryGapMarker } from './ChatOfflineState';
import { readLocalStoreAround, readLocalStoreOlder } from '../../lib/localStore';
import { useFileViewer } from '../ui/file-viewer-context';
import { Input } from '../ui/input';
import { Markdown } from '../ui/markdown';
import { SessionMentionChip } from '../ui/session-mention-chip';
import { Popover, PopoverContent, PopoverTrigger } from '../ui/popover';
import { VaultApprovalFloat, VaultChatRequests } from '../ui/vault-chat-requests';
import { VaultProvisionDialogProvider, VaultRequestCard } from '../ui/vault-request-card';
import { BackendAvatar, StatusPill } from '../visual';
import { usePendingVaultRequests } from '../../lib/usePendingVaultRequests';
import { useCoalescedWrite } from '../../lib/useCoalescedWrite';
import { hasInAppBackEntry } from '../../lib/navigationHistory';
import { Composer, type ComposerAttachment, type ComposerHandle, type ComposerProps } from './Composer';
import { formatMentionsPlainText, type MentionReference } from '../../lib/mentions';
import { bindCitations, remapCitations } from '../../lib/citations';
import { QuickReplies } from './QuickReplies';
import { QueuedAttachmentGroup, QueuedAttachmentSheet } from './QueuedAttachments';
import { ActivityCard, ActivityChip } from './AgentActivityGroup';
import {
  activityGroupsForForeground,
  activityRowFromMessage,
  hasUnconfirmedHostedInterruption,
  groupFromWire,
  initialLiveActivity,
  isActivityMessageType,
  liveActivityReducer,
  shouldShowRunningCard,
  type ActivityForeground,
  type ActivityGroup,
  type ActivityRow,
  type LiveActivityEvent,
  type LiveActivityState,
  type TurnActivityGroupWire,
} from '../../lib/agentActivity';
import { errorMessage } from '@/lib/errorMessage';
import { pendingInitialMessageHandoff } from '@/lib/chatInitialMessage';
import { messageAuthorAgent, sessionAgentBackend, sessionAgentDisplayName } from './sessionAgentName';
import { useModelHubRecovery } from '../../lib/modelHubRecovery';
import { agentDisplayLabel, backendDisplayLabel, isConfiguredAssistantId } from '@/lib/agentBackends';

// While a turn is in flight, reconcile the working/Stop state against the
// controller on this cadence (the backend ``GET /turn-state`` is authoritative).
// This recovers a DROPPED ``turn.end`` without ever killing a live turn on a
// timer: there is no turn-duration timeout, so a long agent (which can run for
// hours) keeps Stop + the indicator for as long as ``/turn-state`` reports
// ``in_flight:true``; only an idle reading (past the post-send grace) clears it.
const WORKING_RECONCILE_INTERVAL_MS = 60 * 1000;

// Grace window after we optimistically set ``working`` from a local send before
// an idle ``/turn-state`` reading is trusted to CLEAR it. A just-sent turn isn't
// registered in the controller's in-flight map until POST→dispatch_async lands,
// so an idle snapshot taken inside that gap is a false negative — wait this long
// (comfortably above dispatch latency) before letting a reconnect/visibility
// idle check clear Stop. A genuinely stale turn (missed ``turn.end``) was set
// working far longer ago than this, so it still clears (Codex P2).
const WORKING_SETTLE_GRACE_MS = 4000;
const ACTIVITY_RECONCILE_INTERVAL_MS = 10 * 1000;

const emptyRuntimeState = (): SessionRuntimeState => ({
  in_flight: false,
  foreground: 'idle',
  native_turn_started: false,
  pending_input_count: 0,
  background_activities: [],
  pending_activity_output_count: 0,
  connection: 'unknown',
});

const backgroundActivitySignature = (
  state: Pick<SessionRuntimeState, 'background_activities' | 'pending_activity_output_count'>,
): string => {
  const items = (state.background_activities ?? [])
    .map((item) => JSON.stringify([item.id, item.status, item.updated_at]))
    .sort()
    .join(',');
  return `${state.pending_activity_output_count ?? 0}|${items}`;
};

// Client-side marker for the last successful (or in-flight) idle activity
// summary read. ``GET /api/sessions/<id>/turn-state`` carries no server-side
// activity version/sequence marker today, so steady idle ticks compare the
// session id, turn epoch, live generation, recovery invalidation sequence,
// and background-activity signature.
type PrefetchedActivitySummary = {
  sessionId: string;
  promise: Promise<{ groups: TurnActivityGroupWire[] }>;
  fetchSeq: number;
  turnEpoch: number;
  recoverySeq: number;
  liveGen: number;
  backgroundSig: string;
};

type IdleActivitySummaryMarker = {
  sessionId: string;
  turnEpoch: number;
  liveGen: number;
  recoverySeq: number;
  backgroundSig: string;
};

const sameIdleActivitySummaryMarker = (
  a: IdleActivitySummaryMarker | null,
  b: IdleActivitySummaryMarker,
): boolean => (
  a !== null
  && a.sessionId === b.sessionId
  && a.turnEpoch === b.turnEpoch
  && a.liveGen === b.liveGen
  && a.recoverySeq === b.recoverySeq
  && a.backgroundSig === b.backgroundSig
);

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
const MAX_RETAINED_MESSAGES = 300;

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
// A write that held the reader's place, put back by the platform within this
// long (iOS finishing a scroll animation of its own: measured 80 ms after the
// write), is made once more.
const TAKEBACK_WINDOW_MS = 250;
// iOS also sends ``scrollend`` for a write of ours, 10-30 ms after it, while
// its own momentum goes on (measured on iOS 27). One this soon after our last
// write does not end the platform's scrolling.
const SCROLLEND_AFTER_WRITE_MS = 100;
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
/** Whether a request failed without the server refusing it: no answer at all
 *  (offline, a timeout), or the server, or the tunnel to it, failing. A refusal
 *  (any 4xx) is the server's say about the chat, and the saved copy defers to it. */
const serverUnreachable = (error: unknown): boolean => {
  const status = (error as { status?: unknown } | null)?.status;
  return typeof status !== 'number' || status >= 500;
};

// The server answered that this chat is not there for the reader: deleted, or
// outside what they may read.
const sessionUnavailable = (error: unknown): boolean => {
  const status = (error as { status?: unknown } | null)?.status;
  return status === 404 || status === 403;
};

// One older page: ``loadOlderMessages`` asks for this many rows.
const OLDER_PAGE_SIZE = 50;
// Restoring an unanswered send (lib/unacknowledgedSends): how far older history is
// read for one the instance may hold, and how soon a refused restore is tried again.
const RESTORE_MAX_OLDER_PAGES = 10;
const RESTORE_CLOCK_SKEW_MS = 15 * 60_000;
const RESTORE_RETRY_MS = 1_000;
const RESTORE_RETRY_MAX_MS = 60_000;
// Wheel events have no gesture-end event; an idle gap ends a momentum burst.
const PAGING_WHEEL_IDLE_MS = 200;

// Display label for the archive chord (⇧⌘D / Ctrl+Shift+D). Resolved once at
// module load — the platform can't change mid-session — and shown as the archive
// row's hint so the shortcut is discoverable instead of folklore.
const ARCHIVE_SHORTCUT_LABEL = archiveSessionShortcutLabel();

const INLINE_MEDIA_IMAGE_RE = /!\[[^\]]*\]\((\/api\/media\/[^)\s]+)\)/g;
const EMPTY_IMAGE_URLS: readonly string[] = [];
const messageImageUrlsCache = new WeakMap<WorkbenchMessage, readonly string[]>();

function extractMessageImageUrls(m: WorkbenchMessage): readonly string[] {
  const cached = messageImageUrlsCache.get(m);
  if (cached) return cached;
  let urls: string[] | null = null;
  for (const att of readMessageAttachments(m.content)) {
    if (att.image && att.url) {
      urls ??= [];
      urls.push(att.url);
    }
  }
  if (m.text && m.text.includes('/api/media/')) {
    INLINE_MEDIA_IMAGE_RE.lastIndex = 0;
    let match: RegExpExecArray | null;
    while ((match = INLINE_MEDIA_IMAGE_RE.exec(m.text)) !== null) {
      urls ??= [];
      urls.push(match[1]);
    }
  }
  const result = urls ?? EMPTY_IMAGE_URLS;
  messageImageUrlsCache.set(m, result);
  return result;
}

// One session write (see `SessionPatchWrite` in sessionRowRefresh): the chat's
// gate is replaced on navigation, so the write carries the one it was made under.
type SessionPatchWrite = SharedSessionPatchWrite<WorkbenchSession>;

// ui/design: chat/conversation/default — the inline header replaces the old "Session
// settings" dialog. Title is click-to-edit; the cyan-bordered pill on the
// right opens a single popover that drives agent / model / effort all at
// once so the user doesn't have to navigate three different menus.
//
// Transcript model (session/page-scoped, NOT per-turn): on mount we load the
// persisted history once, then subscribe to this session's ``message.new`` for
// as long as the page is open — so EVERY message lands live, including agent
// replies the user didn't trigger (scheduled task / watch / proactive). Sending
// is a plain fire-and-forget POST; the reply arrives over the same stream.
export const ChatPage: React.FC = () => {
  const { sessionId } = useParams<{ sessionId: string }>();
  const { t } = useTranslation();
  const navigate = useNavigate();
  const { showToast } = useToast();
  const location = useLocation();
  // Deep-link target: the search palette routes to /chat/<session>?msg=<message>
  // (P3 contract). When set, the jump effect below scrolls to + briefly
  // highlights that message, fetching a centered window around it if it isn't
  // in the loaded transcript. The param is cleared after handling so a
  // re-render / visibility gap-recovery can't re-trigger the jump.
  const [searchParams, setSearchParams] = useSearchParams();
  const deepLinkMessageId = searchParams.get('msg');
  // A "show me the chat" navigation carries ?view=chat (see sessionChatPath({ showChat:
  // true })) — a general signal that this navigation must leave Show Page mode.
  const showChatSignal = searchParams.get('view') === 'chat';
  // A notification tap carries ?from=notification (core/web_push_notifications.py).
  const openedFromNotification = searchParams.get('from') === 'notification';
  const api = useApi();
  const {
    capabilities,
    readerPrincipal,
    provisional: readerProvisional,
  } = useInstanceAuthorization();
  // A Bot's permanent conversation (docs/plans/bots.md D5): the header shows the
  // Bot, and the Session cannot be archived or renamed. The id namespace says so
  // before the Bot list has answered; the list supplies the face.
  const { bots, listed: botsListed, canManage: canManageBots, displayName: botDisplayName, botForSession } = useBots();
  const botConversation = isBotSessionId(sessionId);
  const [sessionCanChat, setSessionCanChat] = useState(false);
  const canChat = capabilities.can_chat && sessionCanChat;
  const canUseShowPages = capabilities.can_use_show_pages;
  const canCreateShowPage = canUseShowPages && canChat;
  const [showPageAccessResult, setShowPageAccessResult] = useState<{
    sessionId: string;
    probe: ShowPageAccessProbe;
  } | null>(null);
  const showPageAccessProbeGenerationRef = useRef(0);
  const currentShowPageAccessProbe = canUseShowPages
    && showPageAccessResult?.sessionId === sessionId
    ? showPageAccessResult?.probe ?? null
    : null;
  const showPageAccess = currentShowPageAccessProbe?.status === 'granted'
    ? currentShowPageAccessProbe.access
    : null;
  const showPageRestoreAccess = showPageRestoreAccessDecision(
    canCreateShowPage,
    currentShowPageAccessProbe,
  );
  const { canOpen: canOpenShowPage, canManage: canManageShowPage } = showPageHeaderAccess(
    canCreateShowPage,
    showPageAccess,
  );
  // This session's own unread state, plus the mark-read write. Neither needs the
  // feed page, so this component never asks for one; whether the document loads
  // one at all is decided by the sidebar, which mounts on desktop only.
  const { unreadBySession, markRead: markInboxRead, inboxSessions } = useWorkbenchInbox({ feed: false });
  const { focusedId: foregroundAppWindowId, focusCanvas } = useWindowManager();
  const isDesktop = useIsDesktop();
  const routeSurfaceActive = useRouteSurfaceActive();
  const windowChrome = useDesktopWindowChrome();
  const pageActive = usePageActive();
  const pagePresented = usePagePresented();
  // The mobile chat surface is a fixed full-screen flex column; this keeps the
  // composer glued to the iOS keyboard (settle-then-correct; see the hook).
  const chatSurfaceRef = useRef<HTMLDivElement>(null);
  useIosKeyboardInset(chatSurfaceRef);

  // Loaded session (null while bootstrapping — ChatPage renders a loader until
  // it's set). Lifted above the composer bridge + show-page logic that gate on it.
  // Two ways to move it, by provenance: ``installFromServer`` for anything the
  // server sent (an open write is re-applied on top of it), ``applyLocal`` for
  // this document's own optimistic state. The raw setter is deliberately out of
  // scope — see ``useChatSessionRow``.
  const { session, installFromServer: installServerSession, applyLocal: applyLocalSession } =
    useChatSessionRow<WorkbenchSession>();
  const sessionRowRefreshGateRef = useRef(createSessionRowRefreshGate());
  // Archive is terminal: an archived transcript stays fully readable (search's
  // "include archived" opt-in links straight here) but every mutation is refused
  // server-side, so the chat renders read-only — no composer, no rename, no
  // re-route, no transcript control that would write to the session, and no Show
  // Page controls (archive takes the page offline and refuses to create one, so
  // Visualize and Share could only fail; see showPageControlActions).
  //
  // A ``visibility === 'system'`` session is read-only for a DIFFERENT reason and to
  // the same depth: the runtime owns the row (the workspace-notifications session the
  // Inbox links to) and the messages POST answers 403 ``reserved_session``. The reason
  // is carried alongside because only the COPY differs — nothing here may call such a
  // session archived.
  const readOnlyReason = sessionReadOnlyReason(session);
  const readOnly = isSessionReadOnly(session);
  const writable = canChat && !readOnly;
  const metadataWritable = sessionCanChat && !readOnly;
  // The shared Messaging settings use this same capability boundary: Editors
  // can persist display preferences, while Viewers can only observe them.
  const canEditAgentActivityVisibility = capabilities.can_chat || capabilities.can_use_system;

  // Chat-page-wide drag-and-drop: dropping files anywhere over the chat surface
  // (not just the input row) stages them on the composer via its imperative
  // handle. Desktop-only in practice — touch fires no drag events — and disabled
  // until a session exists (the upload endpoint is session-scoped) or when the
  // session is archived (staged files could never be sent).
  const composerRef = useRef<ComposerHandle>(null);
  const { dragging: fileDragging, handlers: fileDropHandlers } = useFileDrop(
    (files) => composerRef.current?.addFiles(files),
    { disabled: !sessionId || !writable },
  );

  // Show Page toggle: swap the chat surface (transcript + composer, NOT the
  // header bar) for this session's Show Page in an iframe, and back. Declared
  // before the composer bridge target, which depends on showPageMode.
  const [showPageMode, setShowPageMode] = useState(false);
  const [showPageBusy, setShowPageBusy] = useState(false);
  const [showPageViewResolved, setShowPageViewResolved] = useState(false);
  // One authority invalidates an in-flight restore/open when the user explicitly
  // chooses Chat (including a same-session ?view=chat navigation).
  const showPageRequestRef = useRef(0);
  useEffect(
    () => () => {
      // External launches resolve after an async ensure. Once this page has
      // unmounted, none of those prepared actions may still open or pin it.
      showPageRequestRef.current += 1;
    },
    [],
  );
  const showPageRestoreAttemptRef = useRef<string | null>(null);
  const selectChatView = useCallback((sid: string, remember: boolean) => {
    showPageRequestRef.current += 1;
    setShowPageMode(false);
    setShowPageBusy(false);
    if (remember) writeChatViewMode(sid, 'chat');
  }, []);
  // Sessions whose first-open visualize prompt failed to send — retry it on the
  // next toggle (the page row already exists, so `existed` alone won't re-prompt).
  const showPagePromptRetryRef = useRef<Set<string>>(new Set());
  const [showPageUrl, setShowPageUrl] = useState<string | null>(null);
  // Show Page mode as the page actually RENDERS it. A read-only (archived)
  // session withdraws the whole Show Page action cluster — Visualize, Share and
  // the annotation control (see showPageControlActions) — and back-to-chat is
  // that same Visualize button, so a tab that was ALREADY framing the page when
  // the session went archived (the stale-tab 409-convergence path) would
  // otherwise be stranded on a page it can no longer leave, and which archive
  // already forced offline. Fall back to the transcript instead.
  //
  // Derived rather than an effect on purpose: the fallback lands in the SAME
  // render that flips ``readOnly``. An effect would first commit one frame with
  // the chat surface still hidden and the iframe already gone — a blank chat.
  const showPageAccessDenied = showPageRestoreAccess === 'deny';
  const showPageActive = isShowPageActive(readOnly, showPageMode, showPageAccessDenied);
  // The voice chord belongs to the active Chat page, not to whichever child
  // happens to hold focus. Capture lets it win before the rich editor handles a
  // user-configured chord such as Ctrl+Z. Starting remains limited to a writable,
  // visible Chat surface; once recording, Composer still accepts the chord as
  // Finish after focus moves elsewhere in this document.
  const voiceShortcutCanStart = routeSurfaceActive && pageActive && writable && !showPageActive;
  useRouteSurfaceWindowEvent('keydown', (event) => {
    composerRef.current?.handleVoiceShortcut(event, voiceShortcutCanStart);
  }, true, true);
  // True while the share popover is open. The popover floats over the Show Page
  // iframe; making the iframe inert lets an outside tap there reach the parent
  // document so the (non-modal) popover dismisses, without modal-blocking the
  // sibling header buttons (which would then need two taps).
  const [shareOpen, setShareOpen] = useState(false);
  // True while the mobile annotation mode-picker popover is open. Like the share
  // popover it floats over the iframe, so it also makes the iframe inert.
  const [annotateOpen, setAnnotateOpen] = useState(false);
  // postMessage bridge to the Show Page iframe: sends annotation control
  // messages and derives the header control's state from the overlay's state
  // broadcasts (contract §3). Keyed off showPageMode+showPageUrl (null while the
  // iframe is hidden) so leaving Show Page mode resets state to unknown — else
  // closing then reopening the SAME session's page (showPageUrl unchanged) would
  // show the stale enabled/mode and could send control messages to the freshly
  // remounted overlay before it rebroadcasts. Re-points reset via the URL change.
  const annotation = useShowPageAnnotation(showPageActive ? showPageUrl : null, sessionId);
  useEffect(() => {
    const sid = sessionId;
    if (!sid || !showPageAccessDenied) return;
    // The derived showPageActive value already withdrew the iframe in this
    // render. Persist the fallback and invalidate any in-flight ensure so a
    // late response cannot re-open content after access was revoked.
    showPageRestoreAttemptRef.current = sid;
    selectChatView(sid, true);
    setShowPageUrl(null);
  }, [selectChatView, sessionId, showPageAccessDenied]);
  const probeShowPageAccess = useCallback(async (targetSessionId: string) => {
    const generation = ++showPageAccessProbeGenerationRef.current;
    try {
      const nextProbe = await api.probeShowPageAccess(targetSessionId);
      if (generation !== showPageAccessProbeGenerationRef.current) return;
      setShowPageAccessResult({ sessionId: targetSessionId, probe: nextProbe });
    } catch {
      if (generation !== showPageAccessProbeGenerationRef.current) return;
      setShowPageAccessResult({
        sessionId: targetSessionId,
        probe: { status: 'error', access: null },
      });
    }
  }, [api]);
  useEffect(() => {
    if (!sessionId || !canUseShowPages) return undefined;
    void probeShowPageAccess(sessionId);
    return () => {
      showPageAccessProbeGenerationRef.current += 1;
    };
  }, [canUseShowPages, probeShowPageAccess, sessionId]);
  // The mounted Show Page frame, so parent-level chords can also be bound inside
  // its document (see the ⌘⇧D effect). Stable callback + ref, never state: a ref
  // callback that set state would re-create itself on every commit and re-attach
  // forever. Effects run after refs are attached, so the frame is here in time.
  const showPageFrameRef = useRef<HTMLIFrameElement | null>(null);
  const annotationSetIframe = annotation.setIframe;
  const setShowPageIframe = useCallback<React.RefCallback<HTMLIFrameElement>>(
    (node) => {
      showPageFrameRef.current = node;
      annotationSetIframe(node);
    },
    [annotationSetIframe],
  );
  useEffect(() => {
    // ChatPage is reused across :sessionId. Clear the previous frame immediately;
    // once the new session row loads, the restore effect below applies its own
    // remembered view through the same open path as a user click.
    showPageRestoreAttemptRef.current = null;
    setShowPageViewResolved(false);
    selectChatView(sessionId ?? '', false);
    setShowPageUrl(null);
  }, [selectChatView, sessionId]);

  // Honor the ?view=chat "show me the chat" signal ONCE: leave Show Page mode and strip
  // the param. This makes the intent work even for a same-session jump (where the
  // :sessionId path doesn't change, so the reset-on-sessionId effect above never fires);
  // stripping it (like the ?msg jump below) keeps it a no-op on every render afterwards.
  useEffect(() => {
    if (!showChatSignal) return;
    const sid = sessionId ?? '';
    showPageRestoreAttemptRef.current = sid || null;
    selectChatView(sid, true);
    setShowPageViewResolved(true);
    const next = new URLSearchParams(window.location.search);
    next.delete('view');
    setSearchParams(next, { replace: true });
  }, [selectChatView, sessionId, showChatSignal, setSearchParams]);

  // Publish this chat's composer to the ComposerBridge so the sidebar's
  // "reference this session" action can insert a #<session> mention into the
  // open chat's input.
  const insertSessionReference = useCallback(
    (refSessionId: string, title?: string | null) =>
      composerRef.current?.insertSessionReference(refSessionId, title),
    [],
  );

  // Chat-selection toolbar actions. "Quote" appends the quoted selection to the
  // current composer; "Ask in a new session" forks this session and seeds the
  // fork's draft with the same quote, then navigates to it.
  const quoteSelectionToComposer = useCallback(
    // Trailing space so the user's next typed text is separated from the quote.
    (text: string) => composerRef.current?.appendText(quoteText(text) + ' '),
    [],
  );
  const askInNewSession = useCallback(
    async (text: string) => {
      if (!sessionId) return;
      try {
        const forked = await api.forkSession(sessionId);
        if (!forked?.id) return;
        // setSessionDraft returns {ok:false} for a non-OK response (it doesn't
        // throw), so check it before navigating — don't strand the user in a
        // fork with an empty composer and a lost selection.
        // Trailing space so typing continues separated from the quote.
        const saved = await api.setSessionDraft(forked.id, quoteText(text) + ' ');
        if (!saved?.ok) {
          showToast(t('chat.selection.askFailed'), 'error');
          return;
        }
        navigate(`/chat/${encodeURIComponent(forked.id)}`);
      } catch {
        showToast(t('chat.selection.askFailed'), 'error');
      }
    },
    [sessionId, api, navigate, showToast, t],
  );
  // Null target hides that sidebar action unless the composer is actually
  // mounted + insertable: a chat is open (sessionId), its session has loaded
  // (before that ChatPage shows a loader — the composer isn't rendered yet), and
  // the Show Page iframe hasn't replaced the composer. Otherwise an insert would
  // silently no-op against a null composerRef. An archived (read-only) chat is
  // also not insertable — its composer is disabled, so the insert would land in a
  // box that can never be sent.
  const composerTarget = useMemo<ComposerInsertTarget | null>(
    () =>
      sessionId && session != null && !showPageActive && writable
        ? { sessionId, insertSessionReference }
        : null,
    [sessionId, session, showPageActive, writable, insertSessionReference],
  );

  // Pending vault requests for this session. Provision requests are attached to
  // the Agent reply that announced them; access/sign retain the approval flow.
  const { requests: vaultRequests, refresh: refreshVaultRequests } = usePendingVaultRequests(
    capabilities.can_use_vault_secrets ? (sessionId ?? '') : '',
  );
  // All pending approval (access/sign) requests for this session govern the
  // float's mount and dialog lifetime. Provision requests never enter it.
  const pendingApprovals = useMemo(
    () => vaultRequests.filter(isVaultApprovalRequest),
    [vaultRequests],
  );
  const [offscreenApprovals, setOffscreenApprovals] = useState<VaultRequest[]>([]);

  // Back returns to the page the user came from, not a hardcoded inbox. The
  // history index is the source of truth: replaceState can assign a non-default
  // location key without creating an entry that can actually be popped.
  const goBack = useCallback(() => {
    if (hasInAppBackEntry(window.history.state)) navigate(-1);
    else navigate('/inbox');
  }, [navigate]);

  const [agents, setAgents] = useState<VibeAgentBrief[]>([]);
  const [defaultAgentName, setDefaultAgentName] = useState<string | null>(null);
  const [messages, setMessages] = useState<WorkbenchMessage[]>([]);
  // A Session row can arrive from lightweight SSE recovery before the combined
  // bootstrap installs this route's messages. Keep that row from exposing the
  // reset empty array as a real empty transcript. The marker survives same-route
  // reconnect/auth refreshes so an already visible chat stays visible.
  const [hydratedTranscriptSessionId, setHydratedTranscriptSessionId] = useState<string | null>(null);
  const [failedBootstrapSessionId, setFailedBootstrapSessionId] = useState<string | null>(null);
  // Frozen once per visit from the initial bootstrap (before mark-read clears the
  // server's read_at). Leaving the route or switching to another Session drops it;
  // backgrounding the App or opening an overlay preserves it.
  const [visitUnread, setVisitUnread] = useState<{
    sessionId: string;
    firstUnreadMessageId: string;
    count: number;
  } | null>(null);
  const visitUnreadCapturedSessionRef = useRef<string | null>(null);
  const [bootstrapUnreadPendingClear, setBootstrapUnreadPendingClear] = useState(0);
  const [unreadJumpTarget, setUnreadJumpTarget] = useState<string | null>(null);
  const [unreadJumpLoading, setUnreadJumpLoading] = useState(false);
  const unreadJumpGenerationRef = useRef(0);
  const cancelPendingUnreadJump = useCallback(() => {
    unreadJumpGenerationRef.current += 1;
    setUnreadJumpTarget(null);
    setUnreadJumpLoading(false);
  }, []);
  // The route whose failed bootstrap said the chat is gone or not readable.
  const [unavailableSessionId, setUnavailableSessionId] = useState<string | null>(null);
  // Ask Vibey (desktop shell) puts a selection into this composer. Unlike the
  // insert target it is published under a Show Page too, so the source can
  // switch back to the conversation first. ui/design: composer/ask-vibey/inserted-zh
  const sessionLoaded = session != null;
  const composeTarget = useMemo<ComposeTarget | null>(
    () =>
      sessionId && sessionLoaded && writable
        ? {
            sessionId,
            composerReady: composeReady({ sessionId, showPageActive, hydratedSessionId: hydratedTranscriptSessionId }),
            showChat: () => selectChatView(sessionId, true),
            appendLine: (text, surface) => composerRef.current?.appendLine(text, surface) ?? false,
            addFiles: (files, surface) => composerRef.current?.stageFiles(files, surface) ?? false,
          }
        : null,
    [sessionId, sessionLoaded, writable, showPageActive, hydratedTranscriptSessionId, selectChatView],
  );
  useRegisterComposerTarget(composerTarget, composeTarget);
  const provisionPlacement = useMemo(
    () => placeVaultProvisionRequests(messages, vaultRequests),
    [messages, vaultRequests],
  );
  // Provision cards belong beside the Agent reply that owns them. Only a request
  // from the latest turn that no reply has claimed yet (typically one the running
  // Agent just made) waits in the transcript footer. Requests whose owner is
  // outside the retained window stay out of it, so opening a Session never turns
  // a historical form into a bottom card.
  // Mirror the latest messages into a ref (updated every render) so effects that
  // must NOT re-run on every message change — chiefly the deep-link jump effect,
  // whose around-fetch would otherwise be cancelled by an SSE/reconcile update —
  // can still read the current transcript without listing ``messages`` as a dep.
  const messagesRef = useRef(messages);
  messagesRef.current = messages;
  const deepLinkWindowHandledRef = useRef(false);
  // The deep link whose window this device's saved rows showed before the
  // server answered.
  const deepLinkWindowShownRef = useRef<string | null>(null);
  const markVaultRequestHidden = useCallback((_requestId: string) => {
    // The merged provision flow keeps inline provision cards beside their
    // owning replies, so hiding a request no longer needs extra local anchor
    // bookkeeping. Keep the provider hook for compatibility and future
    // extension, but make the callback a stable no-op here.
  }, []);
  const denyVaultProvisionRequest = useCallback(
    async (requestId: string) => {
      try {
        const result = await api.denyVaultRequest(requestId);
        if (!result?.ok) return false;
        showToast(t('vaults.requests.denied'), 'warning');
        return true;
      } catch {
        showToast(t('vaults.approval.errors.failed'), 'warning');
        return false;
      }
    },
    [api, showToast, t],
  );
  const [olderCursor, setOlderCursor] = useState<string | null>(null);
  const [loadingOlder, setLoadingOlder] = useState(false);
  const loadingOlderRef = useRef(false);
  // Saved history ends here and the server could not be reached for more: the
  // head of the transcript shows where (docs/plans/local-sync-store.md D4).
  const [historyGap, setHistoryGap] = useState(false);
  // The chat whose bootstrap could not reach the server while it showed what
  // this device saved: it stays, readable, until a bootstrap answers.
  const [offlineSessionId, setOfflineSessionIdState] = useState<string | null>(null);
  const offlineSessionIdRef = useRef<string | null>(null);
  const setOfflineSessionId = useCallback((id: string | null) => {
    offlineSessionIdRef.current = id;
    setOfflineSessionIdState(id);
  }, []);
  // Rows shown from what this device saved rather than from a server answer,
  // while a painted chat could not reach the server: they leave when its
  // bootstrap lands, and with the painted window when the cache stops speaking
  // for the page. Weak, so a row the transcript trimmed away is not kept.
  const savedRowsRef = useRef(new WeakSet<WorkbenchMessage>());
  // True while the loaded window does NOT reach the live tail: entered by a
  // deep-link/search jump into a middle window, AND by the retained-window cap
  // detaching the tail while the reader is scrolled up (see MAX_RETAINED_MESSAGES).
  // Suppresses live append/reconcile and shows the jump-to-latest button, which
  // reloads the tail. Consumers: the SSE-append skip, reconcile skip, the
  // send-path reloadLatest, the inbox mark-read gate, and the Vault footer.
  const [historicalWindow, setHistoricalWindow] = useState(false);
  const historicalWindowRef = useRef(false);
  historicalWindowRef.current = historicalWindow;
  // The transcript footer holds every pending approval plus the provision forms
  // still awaiting a reply. A detached window's end is not the live tail.
  const footerVaultRequests = useMemo(() => {
    const waiting = new Set(
      historicalWindow ? [] : provisionPlacement.awaitingReply.map((request) => request.id),
    );
    return vaultRequests.filter((request) => isVaultApprovalRequest(request) || waiting.has(request.id));
  }, [historicalWindow, provisionPlacement, vaultRequests]);
  // Dictation context: this chat's latest Agent reply and the user's previous message, read
  // when a dictation starts. A window detached from the live tail may not hold either, so it
  // reads the conversation's newest rows instead.
  const readVoiceContext = useCallback((): VoiceContextSource => {
    if (!historicalWindowRef.current) return voiceContextFromMessages(messagesRef.current);
    return sessionId ? loadVoiceContext(api.listSessionMessages, sessionId) : undefined;
  }, [api, sessionId]);
  const oldestLoadedIdRef = useRef<string | null>(null);
  const newestLoadedIdRef = useRef<string | null>(null);
  // Owned here but driven by the Transcript scroller (which reads/writes it in
  // handleScroll / scrollToBottom): true while the viewport is following the live
  // tail. The retained-window trim reads it to decide which end is safe to drop —
  // dropping the oldest rows is invisible only when the reader is pinned to the
  // bottom, far below them.
  const followingTailRef = useRef(true);
  // Set inside the pinned oldest-trim updater so the [messages] effect can
  // re-point the older cursor against the COMMITTED transcript (robust to a racing
  // append, and idempotent under a double-invoked updater). The newest-side trim
  // detaches the tail synchronously at its ingest point, so it needs no deferred
  // signal here.
  const trimmedOldestRef = useRef(false);
  // Deep-link jump (see deepLinkMessageId): the message id the transcript should
  // scroll to once its window is in the DOM, the id to highlight (~3s fade), and
  // the last ``msg`` value already handled so the jump effect runs once per value.
  const [jumpTarget, setJumpTarget] = useState<string | null>(null);
  const [highlightedId, setHighlightedId] = useState<string | null>(null);
  const handledJumpRef = useRef<string | null>(null);
  const highlightTimerRef = useRef<number | null>(null);
  const [messageFontSize, setMessageFontSize] = useState(() => normalizeChatMessageFontSize(undefined));
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  // ``working`` = a turn is in flight for this session (from our send, or any
  // other origin we observe). Drives the thinking bubble + the Send→Stop swap.
  const [working, setWorking] = useState(false);
  // Mirror ``working`` into a ref so recovery paths (reconcile) can tell the
  // activity resync whether a turn is still in flight without re-running on it.
  const workingRef = useRef(working);
  workingRef.current = working;
  const [runtimeState, setRuntimeState] = useState<SessionRuntimeState>(emptyRuntimeState);
  const [eventStreamConnected, setEventStreamConnected] = useState(false);
  const eventStreamConnectedRef = useRef(false);
  // Global background-work banner toggle (spec req 2), persisted server-side.
  // Tri-state: null = not yet known → suppress the banner so a stored "off"
  // never flashes on first paint; resolves to the stored value (ON when absent),
  // or ON on a fetch error so a transient failure can't hide live work.
  const [bannerEnabled, setBannerEnabled] = useState<boolean | null>(null);
  // Chat Agent Activity panel (config.ui.show_agent_activity). Default off = a
  // strict no-op: the backend never streams assistant/tool_call rows and this UI
  // never renders anything, so the transcript is byte-for-byte today's.
  //
  // SINGLE SOURCE OF TRUTH: the durable ``GET /api/sessions/<id>/activity`` endpoint
  // owns ALL settled groups (done / failed / interrupted, their anchors, step
  // counts, durations). The live SSE buffer drives ONLY the in-flight running card.
  // On every settle signal (terminal message.new, turn.end, reconnect, visibility)
  // we clear the buffer and rebuild groups from storage via ``refreshActivity`` —
  // so a lossy/gappy stream can never corrupt a settled chip. There is deliberately
  // NO client-side group reconstruction from the buffer.
  //  - ``activityGroups``: settled turns, set ONLY from the endpoint.
  //  - ``liveState``: the in-flight running-card buffer, a pure generation state
  //    machine (see ``liveActivityReducer``). ``liveStateRef`` is the synchronous
  //    source of truth; ``liveRows`` / ``liveStartedAt`` mirror it for rendering.
  const [showAgentActivity, setShowAgentActivity] = useState(false);
  const showAgentActivityRef = useRef(false);
  showAgentActivityRef.current = showAgentActivity;
  const confirmedAgentActivityVisibilityRef = useRef(false);
  const agentActivityVisibilityRequestRef = useRef(0);
  const [activityGroups, setActivityGroups] = useState<ActivityGroup[]>([]);
  const liveStateRef = useRef<LiveActivityState>(initialLiveActivity());
  const [liveRows, setLiveRows] = useState<ActivityRow[]>([]);
  const [liveStartedAt, setLiveStartedAt] = useState<number | null>(null);
  const [activityCardExpanded, setActivityCardExpanded] = useState(false);
  // Tool-row visibility (``config.ui.show_tool_calls``, default on). Global +
  // cross-device: the eye pill and the Settings toggle write the same config field.
  const [showToolCalls, setShowToolCalls] = useState(true);
  const toggleToolCalls = useCallback(() => {
    setShowToolCalls((prev) => {
      const next = !prev;
      // Optimistic; persist the minimal ui patch (save_config deep-merges). A failed
      // save leaves the local flag as the user set it for this session.
      void api.mutateConfig([setConfigField(['ui', 'show_tool_calls'], next)]).catch(() => {});
      return next;
    });
  }, [api]);
  const [expandedActivity, setExpandedActivity] = useState<Record<string, boolean>>({});
  const [loadingActivity, setLoadingActivity] = useState<Record<string, boolean>>({});
  // Groups whose lazy detail fetch failed — the chip shows a retry affordance
  // instead of a misleading "no activity" empty state (transient endpoint failure).
  const [activityError, setActivityError] = useState<Record<string, boolean>>({});
  // Coalesce settle-triggered refreshes: a settle burst (terminal + turn.end) runs
  // one in-flight refresh + at most one trailing refresh, never N fetches. A failed
  // settle fetch schedules exactly one bounded retry (the next settle also rebuilds).
  const activityRefreshInFlightRef = useRef(false);
  const activityRefreshPendingRef = useRef(false);
  const activityRefreshPendingPrefetchRef = useRef<PrefetchedActivitySummary | null>(null);
  // Monotonic sequence incremented whenever any `getSessionActivity` request is
  // issued, so a prefetch started alongside bootstrap is discarded if a newer
  // refresh (e.g. SSE turn settle) fired before bootstrap finished.
  const activitySummaryFetchSeqRef = useRef(0);
  // Cross-cycle dedup state for repeated idle turn-state reconciliation ticks.
  const activityRecoverySeqRef = useRef(0);
  const backgroundActivitySigRef = useRef(backgroundActivitySignature(emptyRuntimeState()));
  const lastIdleActivitySummaryRef = useRef<IdleActivitySummaryMarker | null>(null);
  const inFlightIdleActivitySummaryRef = useRef<IdleActivitySummaryMarker | null>(null);
  // The controller-owned state used to interpret an open durable group. This is
  // deliberately tri-state: a route switch starts unknown, so an early activity
  // read cannot turn "not hydrated yet" into a visible interrupted result.
  const activityForegroundRef = useRef<ActivityForeground>('unknown');
  const activityRetryTimerRef = useRef<number | null>(null);
  // Latest ``scheduleActivityRefresh`` (assigned below) so its own async resolution
  // can re-enter for the trailing / retry pass without a definition cycle.
  const scheduleActivityRefreshRef = useRef<(isRetry?: boolean, prefetched?: PrefetchedActivitySummary) => void>(() => {});
  // Advance the live-buffer state machine + mirror it into render state. The ref is
  // updated synchronously so same-tick reads (generation, settled) are current.
  const dispatchLive = useCallback((event: LiveActivityEvent) => {
    const next = liveActivityReducer(liveStateRef.current, event);
    liveStateRef.current = next;
    setLiveRows(next.rows);
    setLiveStartedAt(next.startedAt);
  }, []);
  // Lifecycle guards for ``syncTurnState``'s clear-on-idle (Codex P2):
  //  - ``turnEpochRef`` fences lifecycle changes and confirmed live state.
  //    Runtime reads capture it before requesting: a stale snapshot cannot clear
  //    a newer Turn or revive a settled Turn's recovery.
  //  - ``workingSetAtRef`` records when we last set working true, so syncTurnState
  //    can ignore an idle reading that lands inside the post-send registration gap.
  const turnEpochRef = useRef(0);
  // Material recovery invalidations may overlap: only the latest read can
  // install a snapshot, including an empty one that clears an earlier wait.
  const turnStateRequestRef = useRef(0);
  const workingSetAtRef = useRef(0);
  // ``working`` was seeded at paint from the freshest known Session status (the
  // list's row, else the snapshot's) and no live signal has confirmed it since.
  // Every live "running" goes through ``markWorking``, which clears this; the
  // bootstrap's answer clears what is still only seeded.
  const workingSeededRef = useRef(false);
  // Something live about this route's turn arrived (a turn start or end, a
  // turn-state answer, the bootstrap's turn state, or this tab's own send).
  // From then on the paint seeds nothing: a guess never overrides what is known.
  const turnKnownRef = useRef(false);
  // A single pending "re-check after the post-send grace expires" timer + a ref
  // to the latest syncTurnState, so an idle reading that arrives INSIDE the grace
  // (which we can't trust to clear yet) still gets re-evaluated once the grace
  // passes — otherwise a quick turn whose turn.end was missed leaves Stop stuck
  // until the next reconcile poll (Codex P2).
  const graceResyncRef = useRef<number | null>(null);
  const syncTurnStateRef = useRef<(() => void) | null>(null);
  // Mark a turn as live: bump the epoch + stamp the time, then show Stop. Used by
  // every "a turn is starting now" path so clear-on-idle stays race-safe. Also sets
  // ``workingRef`` synchronously so a settle refresh in the same tick reads it.
  const markWorking = useCallback(() => {
    if (!workingRef.current) {
      setRuntimeState((current) => ({ ...current, model_recovery: [] }));
    }
    // Authoritative running can arrive after an early idle read on navigation.
    // Resume before hydrating, so the next live row cannot discard that history.
    if (liveStateRef.current.settled) dispatchLive({ type: 'turn_start' });
    turnEpochRef.current += 1;
    lastIdleActivitySummaryRef.current = null;
    inFlightIdleActivitySummaryRef.current = null;
    workingSetAtRef.current = Date.now();
    activityForegroundRef.current = 'running';
    workingSeededRef.current = false;
    turnKnownRef.current = true;
    workingRef.current = true;
    setWorking(true);
  }, [dispatchLive]);

  // ----- Agent Activity: the live buffer feeds ONLY the in-flight running card, as
  // a pure generation state machine (see liveActivityReducer). Settled groups come
  // exclusively from the durable endpoint (refreshActivity). -----
  const ingestActivityRow = useCallback(
    (msg: WorkbenchMessage) => {
      dispatchLive({ type: 'row', row: activityRowFromMessage(msg), now: Date.now() });
    },
    [dispatchLive],
  );
  // Rebuild ALL settled groups from durable storage — the single source of truth —
  // for the generation ``issuedGen`` this refresh was scheduled for. Returns false
  // when the fetch fails so the caller can schedule a bounded retry. The live buffer
  // is only touched when the resolution is still for the CURRENT generation (a newer
  // turn.start bumped it → a late resolution is a structural no-op).
  const refreshActivity = useCallback(
    async (
      issuedGen: number,
      prefetched?: PrefetchedActivitySummary,
    ): Promise<boolean> => {
      const sid = sessionIdRef.current;
      if (!sid || !showAgentActivityRef.current) return true;
      // Only reuse a bootstrap-parallel prefetch if no newer activity fetch or
      // lifecycle/recovery invalidation superseded it since issuance.
      const canUsePrefetch = Boolean(
        prefetched
        && prefetched.sessionId === sid
        && prefetched.fetchSeq === activitySummaryFetchSeqRef.current
        && prefetched.turnEpoch === turnEpochRef.current
        && prefetched.recoverySeq === activityRecoverySeqRef.current
        && prefetched.liveGen === issuedGen
        && prefetched.backgroundSig === backgroundActivitySigRef.current,
      );
      const epochAtRequest = canUsePrefetch ? prefetched!.turnEpoch : turnEpochRef.current;
      const recoverySeqAtRequest = canUsePrefetch ? prefetched!.recoverySeq : activityRecoverySeqRef.current;
      const backgroundSigAtRequest = canUsePrefetch ? prefetched!.backgroundSig : backgroundActivitySigRef.current;
      const idleMarkerAtRequest: IdleActivitySummaryMarker | null =
        activityForegroundRef.current === 'idle'
          ? {
              sessionId: sid,
              turnEpoch: epochAtRequest,
              liveGen: issuedGen,
              recoverySeq: recoverySeqAtRequest,
              backgroundSig: backgroundSigAtRequest,
            }
          : null;
      inFlightIdleActivitySummaryRef.current = idleMarkerAtRequest;
      let res: { groups: TurnActivityGroupWire[] };
      try {
        if (canUsePrefetch) {
          res = await prefetched!.promise;
          if (sid !== sessionIdRef.current || !showAgentActivityRef.current) return true;
          // If a turn finished between issuing the parallel prefetch and reading
          // bootstrap's idle turn_state, the early prefetch can still carry an
          // `open: true` group. Discard it and refetch fresh so a finished turn
          // can never flash as an orange interrupted chip.
          if (
            activityForegroundRef.current === 'idle'
            && (res.groups ?? []).some((group) => group.open)
          ) {
            activitySummaryFetchSeqRef.current += 1;
            res = await api.getSessionActivity(sid);
          }
        } else {
          activitySummaryFetchSeqRef.current += 1;
          res = await api.getSessionActivity(sid);
        }
      } catch {
        if (inFlightIdleActivitySummaryRef.current === idleMarkerAtRequest) {
          inFlightIdleActivitySummaryRef.current = null;
        }
        if (sid === sessionIdRef.current) {
          lastIdleActivitySummaryRef.current = null;
        }
        return false; // transient failure → caller retries; a stale card is hidden by the working gate
      }
      if (inFlightIdleActivitySummaryRef.current === idleMarkerAtRequest) {
        inFlightIdleActivitySummaryRef.current = null;
      }
      if (sid !== sessionIdRef.current || !showAgentActivityRef.current) return true;
      const fetched = (res.groups ?? []).map(groupFromWire);
      // Interpret an open group against the LATEST controller state, not the state
      // from when this request started. A chat switch can hydrate ``running`` while
      // an earlier unknown-state request is in flight; committing the stale boolean
      // is the orange interrupted-chip flash this boundary prevents.
      const foreground = activityForegroundRef.current;
      const { settled: groups, inflight } = activityGroupsForForeground(fetched, foreground);
      // Settled groups are always safe to replace (storage is authoritative);
      // preserve already-loaded rows so a resync doesn't force a re-fetch on expand.
      setActivityGroups((prev) => {
        const prevRows = new Map(prev.filter((g) => g.rows).map((g) => [g.id, g.rows] as const));
        return groups.map((g) => (g.rows || !prevRows.has(g.id) ? g : { ...g, rows: prevRows.get(g.id) }));
      });
      if (inflight) {
        lastIdleActivitySummaryRef.current = null;
        // A live tail does not prove history is loaded. Always reconcile the
        // current running generation with its durable rows; the reducer merges
        // overlap and keeps live events that arrived during this read.
        if (liveStateRef.current.gen === issuedGen && !liveStateRef.current.settled) {
          try {
            const wire = await api.getSessionActivityGroup(sid, inflight.id);
            if (sid !== sessionIdRef.current || !showAgentActivityRef.current) return true;
            if (activityForegroundRef.current !== 'running') return true;
            const rows = groupFromWire(wire).rows ?? [];
            if (rows.length > 0) {
              const startMs = Date.parse(rows[0].created_at);
              dispatchLive({
                type: 'rehydrate_for_gen',
                gen: issuedGen,
                rows,
                startedAt: Number.isFinite(startMs) ? startMs : Date.now(),
              });
            }
          } catch {
            return false; // use the same bounded retry as a failed summary read
          }
        }
      } else if (foreground === 'idle') {
        // Authoritative idle: clear the finished buffer so the card swaps to its
        // chip, but only if still the same generation (newer rows are kept).
        dispatchLive({ type: 'clear_for_gen', gen: issuedGen });
        if (
          idleMarkerAtRequest !== null
          && turnEpochRef.current === epochAtRequest
          && activityRecoverySeqRef.current === recoverySeqAtRequest
          && backgroundActivitySigRef.current === backgroundSigAtRequest
          && liveStateRef.current.gen === issuedGen
          && liveStateRef.current.rows.length === 0
        ) {
          lastIdleActivitySummaryRef.current = idleMarkerAtRequest;
        } else {
          lastIdleActivitySummaryRef.current = null;
        }
      } else {
        lastIdleActivitySummaryRef.current = null;
      }
      return true;
    },
    [api, dispatchLive],
  );
  // Coalesce settle-triggered refreshes: one in-flight + at most one trailing for
  // the current generation, never N fetches for a settle burst. Each response is
  // interpreted against the latest controller foreground state at commit time. On
  // a transient failure schedule one bounded retry (the next settle also rebuilds).
  const scheduleActivityRefresh = useCallback(
    (isRetry = false, prefetched?: PrefetchedActivitySummary) => {
      if (!showAgentActivityRef.current) return;
      if (activityRefreshInFlightRef.current) {
        activityRefreshPendingRef.current = true;
        // Always overwrite the queued prefetch slot: a trailing non-prefetched
        // refresh (e.g. turn.end / result) must clear any older queued prefetch.
        activityRefreshPendingPrefetchRef.current = prefetched ?? null;
        return;
      }
      activityRefreshInFlightRef.current = true;
      const issuedGen = liveStateRef.current.gen;
      void refreshActivity(issuedGen, prefetched).then((ok) => {
        activityRefreshInFlightRef.current = false;
        if (activityRefreshPendingRef.current) {
          activityRefreshPendingRef.current = false;
          const nextPrefetched = activityRefreshPendingPrefetchRef.current ?? undefined;
          activityRefreshPendingPrefetchRef.current = null;
          scheduleActivityRefreshRef.current(false, nextPrefetched);
        } else if (ok === false && !isRetry && activityRetryTimerRef.current === null) {
          activityRetryTimerRef.current = window.setTimeout(() => {
            activityRetryTimerRef.current = null;
            scheduleActivityRefreshRef.current(true);
          }, 1500);
        }
      });
    },
    [refreshActivity],
  );
  scheduleActivityRefreshRef.current = scheduleActivityRefresh;
  const applyAgentActivityVisibility = useCallback(
    (enabled: boolean) => {
      showAgentActivityRef.current = enabled;
      setShowAgentActivity(enabled);

      if (enabled) {
        // The shortcut means "show me this execution now", not merely "remember
        // the preference for the next turn". Expand first, then hydrate the open
        // durable group while the config write enables subsequent live events.
        setActivityCardExpanded(true);
        scheduleActivityRefresh();
      } else {
        // Bump the generation so detail reads already in flight cannot repopulate
        // the card after it was globally hidden. The next enable hydrates afresh.
        dispatchLive({ type: 'reset' });
        setActivityGroups([]);
        setActivityCardExpanded(false);
        setExpandedActivity({});
        setLoadingActivity({});
        setActivityError({});
        activityRefreshPendingRef.current = false;
        activityRefreshPendingPrefetchRef.current = null;
        lastIdleActivitySummaryRef.current = null;
        inFlightIdleActivitySummaryRef.current = null;
        if (activityRetryTimerRef.current !== null) {
          window.clearTimeout(activityRetryTimerRef.current);
          activityRetryTimerRef.current = null;
        }
      }
    },
    [dispatchLive, scheduleActivityRefresh],
  );
  const setAgentActivityVisibility = useCallback(
    (enabled: boolean) => {
      if (!canEditAgentActivityVisibility) return;
      applyAgentActivityVisibility(enabled);
      const request = ++agentActivityVisibilityRequestRef.current;

      const pendingWrite = api.mutateConfig([
        setConfigField(['ui', 'show_agent_activity'], enabled),
      ]);
      void pendingWrite
        .then(() => {
          confirmedAgentActivityVisibilityRef.current = enabled;
          if (request !== agentActivityVisibilityRequestRef.current) return;
          // Close the small save/streaming gap: rows persisted while the config
          // mutation was in flight are recovered from the durable group.
          if (enabled && showAgentActivityRef.current) scheduleActivityRefresh();
        })
        .catch(() => {
          if (request !== agentActivityVisibilityRequestRef.current) return;
          applyAgentActivityVisibility(confirmedAgentActivityVisibilityRef.current);
        });
    },
    [api, applyAgentActivityVisibility, canEditAgentActivityVisibility, scheduleActivityRefresh],
  );
  // Send-while-busy queue (messages sent while a turn runs, shown above the
  // composer) + the loaded draft to seed the composer with.
  const [queue, setQueue] = useState<WorkbenchMessage[]>([]);
  const [sendingQueueNow, setSendingQueueNow] = useState(false);
  // Each send-now invocation owns its completion state. A request can survive
  // navigation away and back to the same session, so the session id alone is
  // not enough to keep an older request from clearing a newer spinner.
  const queueSendGenerationRef = useRef(0);
  // Queue reads can overlap independently of send-now (for example, a
  // queue.updated event can start a newer read while the post-send refresh is
  // still in flight). Only a read that is not older than the latest committed
  // read may replace the visible queue, so an older response cannot resurrect
  // rows that a newer snapshot already observed as gone or hide newly queued
  // rows.
  const queueReadGenerationRef = useRef(0);
  const committedQueueReadGenerationRef = useRef(0);
  const beginQueueSnapshotRead = useCallback((requestSessionId: string) => {
    const generation = ++queueReadGenerationRef.current;
    return () => {
      if (
        requestSessionId !== sessionIdRef.current
        || generation < committedQueueReadGenerationRef.current
      ) {
        return false;
      }
      committedQueueReadGenerationRef.current = generation;
      return true;
    };
  }, []);
  const [initialDraft, setInitialDraft] = useState<string | null>(null);
  const draftTimerRef = useRef<number | null>(null);
  // The debounced draft save still owed to the server, tagged with the session
  // it belongs to — so a fast session switch flushes it instead of dropping it.
  const draftPendingRef = useRef<{ sessionId: string; text: string } | null>(null);
  // Tracks which session's handed-off initial message we've already replayed
  // (see the initial-message effect below). Keyed by session id, not a global
  // boolean, so a second create-via-chat flow that reuses this ChatPage
  // instance (React Router swaps only the :sessionId) still fires.
  const initialHandledSessionRef = useRef<string | null>(null);
  // The session the component is currently on. Async loads capture their
  // request's sessionId and compare against this before committing state, so a
  // load that resolves after the user switched chats can't leak the previous
  // session's rows into the current one (Codex P2).
  const sessionIdRef = useRef(sessionId);
  sessionIdRef.current = sessionId;
  // The last known window of this chat, shown while its bootstrap is out (see
  // useChatSnapshot). It seeds the same state the bootstrap fills (the Session
  // row, can_chat, Agents, font size), so the chat renders fully formed and
  // usable from the cache; the bootstrap then overwrites each value and may only
  // narrow what the cache allowed, and the server enforces every action. Rows go
  // only onto an empty transcript, and the first live window removes them.
  //
  // ``rowFromSnapshotRef``: the Session row on screen is the seeded one (perhaps
  // with this tab's own edits on top), not a server read for this route, so it
  // never outranks the bootstrap's row. ``liveRowRouteRef``: a server read of
  // the row landed for this route before the paint, so the paint leaves it.
  // ``bootstrapAnsweredRef``: Agents, the default Agent, and the font size are
  // instance-wide, so once any bootstrap answered in this page the snapshot no
  // longer seeds them.
  const rowFromSnapshotRef = useRef(false);
  const liveRowRouteRef = useRef<string | null>(null);
  const bootstrapAnsweredRef = useRef(false);
  // The Session list's live rows (the pulsing status dot), read without
  // activating the tree: whatever the sidebar or Projects page already loaded.
  const projectsTree = useContext(WorkbenchProjectsContext);
  const paintChatSnapshot = useCallback((snapshot: ChatSnapshot, partial: boolean) => {
    // A chat remembered on its Show Page reopens there: no transcript flash first.
    if (!showChatSignal && !openedFromNotification && readChatViewMode(snapshot.session.id) === 'show-page') return false;
    setMessages((prev) => (prev.length === 0 ? snapshot.messages : prev));
    setOlderCursor((prev) => prev ?? snapshot.next_before_id);
    if (liveRowRouteRef.current !== snapshot.session.id) {
      rowFromSnapshotRef.current = true;
      installServerSession(snapshot.session);
    }
    // From the lists alone the chat grant is not known yet: the instance's says
    // whether this reader may chat at all, and the bootstrap may only narrow it.
    setSessionCanChat(partial ? capabilities.can_chat : snapshot.can_chat);
    // A run the list already shows opens as running: the dots and Stop are in
    // place at once, and the bootstrap's turn state corrects them. The list's
    // live row wins over the snapshot's; a Session it shows idle opens idle.
    const projectId = snapshot.session.project_id;
    const listed = projectId
      ? projectsTree?.sessionsOf(projectId).sessions?.find((row) => row.id === snapshot.session.id)
      : undefined;
    if (!turnKnownRef.current && (listed ?? snapshot.session).agent_status === 'running') {
      workingSeededRef.current = true;
      // Not a send: no registration grace holds back an idle answer.
      workingSetAtRef.current = 0;
      workingRef.current = true;
      setWorking(true);
    }
    if (!partial && !bootstrapAnsweredRef.current) {
      setAgents(snapshot.agents);
      setDefaultAgentName(snapshot.default_agent_name);
      setMessageFontSize(normalizeChatMessageFontSize(snapshot.chat_message_font_size ?? undefined));
    }
    return true;
  }, [showChatSignal, openedFromNotification, installServerSession, projectsTree, capabilities.can_chat]);
  // What the lists say about a chat (chatListSeed), for a chat opened with no
  // cached copy as recent: its row from the Projects tree, else from its Inbox
  // row and its Bot, and from the Inbox row its newest message.
  const knownFromLists = useCallback((id: string): ChatListSeed | null => {
    const inboxRow = inboxSessions?.find((row) => row.session_id === id) ?? null;
    const bot = isBotSessionId(id) ? botForSession(id) : undefined;
    const session = listedSession(projectsTree, id, inboxRow?.project_id ?? null)
      ?? (inboxRow || bot ? sessionFromList(id, inboxRow, bot?.agent_name || null) : null);
    if (!session) return null;
    return { session, latest: inboxRow ? latestFromInboxRow(inboxRow) : null };
  }, [inboxSessions, projectsTree, botForSession]);
  const unpaintChatSnapshot = useCallback((rows: ReadonlySet<WorkbenchMessage>) => {
    setMessages((prev) => prev.filter((row) => !rows.has(row)));
    setOlderCursor(null);
    oldestLoadedIdRef.current = null;
    newestLoadedIdRef.current = null;
  }, []);
  // The cache no longer speaks for this page (another reader, a cleared store, a
  // failed bootstrap): nothing it seeded may keep acting.
  const dropChatSnapshot = useCallback((rows: ReadonlySet<WorkbenchMessage> | null) => {
    if (rows) unpaintChatSnapshot(rows);
    // What was read from the store for this window goes with it: it may be
    // another reader's now, or the store was cleared.
    const saved = savedRowsRef.current;
    setMessages((prev) => (prev.some((row) => saved.has(row)) ? prev.filter((row) => !saved.has(row)) : prev));
    savedRowsRef.current = new WeakSet();
    setOfflineSessionId(null);
    setHistoryGap(false);
    setSessionCanChat(false);
    if (workingSeededRef.current) {
      workingSeededRef.current = false;
      workingRef.current = false;
      setWorking(false);
    }
    if (rowFromSnapshotRef.current) {
      rowFromSnapshotRef.current = false;
      applyLocalSession(null);
    }
  }, [unpaintChatSnapshot, applyLocalSession, setOfflineSessionId]);
  const {
    view: chatSnapshotView,
    beginBootstrap: beginChatSnapshotBootstrap,
    release: releaseChatSnapshot,
    isPainted: isChatSnapshotPainted,
    isSavedPaint: isSavedChatPainted,
    whenStoredRead: whenChatSnapshotRead,
    paintKnown: paintKnownChatSnapshot,
  } = useChatSnapshot({
    sessionId,
    paint: paintChatSnapshot,
    knownFromLists,
    unpaint: unpaintChatSnapshot,
    drop: dropChatSnapshot,
  });
  // Same-route refreshes can overlap (for example, the initial load and an
  // authorization refresh). Only the latest bootstrap may commit state: a
  // superseded success or failure describes an older authorization snapshot.
  // What the reader sent and the server has not answered yet (usePendingSends),
  // drawn below the live rows; ``sentRowFollow`` brings it into view.
  const {
    rows: transcriptRows,
    queueRows,
    stripRows,
    undecidedRows: undecidedSendRows,
    pendingIds: pendingRowIds,
    add: addPendingSend,
    move: movePendingSend,
    settle: settlePendingSend,
  } = usePendingSends(sessionId, messages, queue, { steeringInTranscript: botConversation });
  const [sentRowFollow, setSentRowFollow] = useState(0);
  // Sends the server queued, by client id. Each keeps its pending row until its
  // message is shown elsewhere: in the queue strip (a queue read begun after it
  // was queued lists it), or, once such a read no longer lists it because a turn
  // took it, in a transcript read begun after that one (the claimed projection or
  // the Message, perhaps merged with other input). See refreshQueue and
  // beginTranscriptSnapshotRead; reads are numbered by their queue and transcript
  // read generations.
  const queuedSendsRef = useRef(new Map<string, {
    sessionId: string;
    deliveryId: string;
    afterQueueRead: number;
    afterTranscriptRead: number | null;
  }>());
  const bootstrapRequestGenerationRef = useRef(0);
  // Bootstrap, recovery, and jump-to-latest all return authoritative live-tail
  // snapshots. Order their successful commits through one generation so an
  // older response cannot restore a claimed projection after a newer
  // post-settlement snapshot removed it. A failed newer read does not suppress
  // an older successful fallback; the next successful generation still wins.
  const transcriptReadGenerationRef = useRef(0);
  const committedTranscriptReadGenerationRef = useRef(0);
  const beginTranscriptSnapshotRead = useCallback((requestSessionId: string) => {
    const generation = ++transcriptReadGenerationRef.current;
    return () => {
      if (
        requestSessionId !== sessionIdRef.current
        || generation < committedTranscriptReadGenerationRef.current
      ) {
        return false;
      }
      committedTranscriptReadGenerationRef.current = generation;
      // A live window lands next: no painted row may stay under it.
      releaseChatSnapshot();
      // ...and it shows every queued send a turn took before it began.
      for (const [clientId, sent] of queuedSendsRef.current) {
        if (sent.sessionId !== requestSessionId || sent.afterTranscriptRead === null) continue;
        if (generation <= sent.afterTranscriptRead) continue;
        queuedSendsRef.current.delete(clientId);
        settlePendingSend(clientId);
      }
      return true;
    };
  }, [releaseChatSnapshot, settlePendingSend]);

  // What came in live for the open chat: the stream delivered it or the reader
  // sent it here. Only those enter the transcript with motion; what a read
  // brings lands still (lib/transcriptMotion). A row is live while it is shown:
  // once it has left (the retained window dropped it, a deep link's window
  // replaced it), or never showed, reading it back is a read. Kept in step in
  // the commit itself, after the transcript's motion has read it: a row added
  // before a render is in what that render shows unless it was dropped.
  const liveMessageIdsRef = useRef(new Set<string>());
  const isLiveMessage = useCallback((id: string) => liveMessageIdsRef.current.has(id), []);
  useLayoutEffect(() => {
    const live = liveMessageIdsRef.current;
    if (live.size === 0) return;
    const shown = new Set(transcriptRows.map((row) => row.id));
    for (const id of live) if (!shown.has(id)) live.delete(id);
  }, [transcriptRows]);
  const appendMessage = useCallback((msg: WorkbenchMessage) => {
    liveMessageIdsRef.current.add(msg.id);
    setMessages((prev) => {
      // Ordered single-row insert (deduped, no full re-sort) so an out-of-order
      // live event can't render a reply ahead of its prompt.
      const next = insertMessageOrdered(prev, msg);
      if (next === prev) return prev; // dup — same reference, React skips
      // Bounded retained window: while following the live tail, drop the oldest
      // overflow (far above the pinned viewport, invisible); the [messages] effect
      // re-points the older cursor at the new oldest (before_id is exclusive) so
      // scroll-up pages them back exactly. The scrolled-up case is handled at the
      // ingest points (onMessageNew / reconcile), which detach the tail instead of
      // growing the DOM — so this path never drops a row the reader can see, and
      // the user's own optimistically-appended sends are always kept.
      if (followingTailRef.current && next.length > MAX_RETAINED_MESSAGES) {
        trimmedOldestRef.current = true;
        return next.slice(next.length - MAX_RETAINED_MESSAGES);
      }
      return next;
    });
  }, []);

  // The header's route and backend lock both come from the durable Session row.
  // Every settled turn refreshes it because turn start may materialize inherited
  // model / effort even on an already-bound legacy session. A missed turn.end is
  // recovered by syncTurnState, which refreshes the row when it clears stale work.
  // Read the global banner toggle once per mount (cached GET). Absent/failed →
  // default ON, so a transient prefs error never hides live background work.
  useEffect(() => {
    let cancelled = false;
    api
      .getWorkbenchPrefs()
      .then((prefs) => {
        if (!cancelled) setBannerEnabled(prefs?.background_work_banner_enabled !== false);
      })
      .catch(() => {
        if (!cancelled) setBannerEnabled(true); // default ON on error
      });
    return () => {
      cancelled = true;
    };
  }, [api]);
  // Authoritative reload of the loaded session row, guarded so a late resolve
  // can't stamp one chat's row onto the chat the user moved to. Best-effort by
  // contract: every caller must already be correct if the request never lands.
  const refreshSessionRow = useCallback(async () => {
    const read = async (allowRetry: boolean): Promise<void> => {
      const id = sessionIdRef.current;
      if (!id) return;
      const isCurrent = await sessionRowRefreshGateRef.current.begin();
      try {
        // cache:false — an earlier refresh (page open / reconnect) may have
        // cached a stale row; reusing it inside the read cache's TTL is exactly
        // what the callers are trying to escape.
        const row = await api.getSession(id, { cache: false });
        if (isCurrent() && row.id === sessionIdRef.current) {
          rowFromSnapshotRef.current = false;
          liveRowRouteRef.current = row.id;
        }
        installServerSession((prev) =>
          isCurrent() && row.id === sessionIdRef.current ? row : prev,
        );
      } catch {
        // If this was still the newest read, one bounded retry prevents a
        // transient failure from discarding an older route-bearing response
        // without turning a persistent outage into an unbounded loop.
        if (allowRetry && isCurrent() && id === sessionIdRef.current) {
          await read(false);
        }
      }
    };
    await read(true);
  }, [api, installServerSession]);

  // Persistence for the header's optimistic edits.
  const sendSessionPatch = useCallback(
    async ({ changes, gate, group }: SessionPatchWrite, patchedId: string): Promise<boolean> => {
      const finishPatch = gate.beginMutation();
      try {
        await api.updateSession(patchedId, changes as any);
        // Do not install the PATCH response: it is only a mutation snapshot and
        // can be older than another committed write. The authoritative refresh
        // on settle is guarded by session id and runs after every active write.
        //
        // The server now holds these fields, so the rollback target moves PAST
        // them: a burst commits in parts (the Agent pick lands, the effort pick
        // folded in behind it is refused), and reverting to where the burst started
        // would undo a change the server took. Only the fields this request
        // carried — the rest of the target is still the pre-burst row.
        commitSessionRowWrite<WorkbenchSession>(patchedId, changes, group);
        return true;
      } catch (err) {
        if (patchedId !== sessionIdRef.current) return false;
        // The archive itself has already converged through the shared
        // ``onSessionArchived`` subscription (the title editor and route picker are
        // gone by the next render, so this PATCH cannot be re-issued). Only the
        // wording is per-verb: the global ``errors.session_archived`` copy that
        // ``handleApiError`` resolved is Show-Page-worded, which is wrong for a
        // rename or a re-route.
        setError(isSessionArchivedError(err) ? t('chat.archived.editBlocked') : (errorMessage(err) ?? String(err)));
        return false;
      } finally {
        finishPatch();
      }
    },
    [api, t],
  );

  // How the clicks made while a request is in flight fold into one follow-up
  // PATCH: ``mergeSessionPatchWrites``. A merged payload that ends up carrying the
  // whole route depended on nothing, and ``sessionWriteStandsAlone`` is what keeps
  // it from being dropped for a failure that says nothing about it.
  const mergeSessionPatch = mergeSessionPatchWrites<WorkbenchSession>;

  // Once per burst, not once per write. On success the read is what makes the
  // optimistic row authoritative again, and it is returned rather than fired and
  // forgotten, so the session counts as saving until it has reconciled. Only for
  // the open chat: a burst for a session the user has navigated away from has
  // nothing on screen to reconcile, and ``refreshSessionRow`` reads whatever IS
  // open.
  const settleSessionPatch = useCallback(
    (patchedId: string, committed: boolean, group: SessionWriteGroup) => {
      // Ends this group's open write — including its overlay, so the re-read below
      // is what those fields show from here on — and hands back what a rejection
      // must restore. Per group: the OTHER group's request stands or falls on its
      // own, so releasing both here would drop an overlay nobody has answered.
      const base = releaseSessionRowWrite<WorkbenchSession>(patchedId, group);
      if (patchedId !== sessionIdRef.current) return;
      if (committed) return refreshSessionRow();
      // A rejected burst lives only in this row, and the re-read is best-effort
      // BY CONTRACT — it swallows its own failure — so it cannot be the rollback:
      // an offline tab would keep showing a title or route the server refused,
      // with the saving indicator already gone. Restore the values the burst
      // replaced instead, and only for the fields it changed: putting the whole
      // pre-burst row back would also undo what arrived meanwhile over SSE (a
      // status flip that made the chat read-only, say), or what the sibling group
      // is still writing — neither of which this burst touched.
      if (base) {
        sessionRowRefreshGateRef.current.invalidate();
        applyLocalSession((prev) => (prev && prev.id === patchedId ? { ...prev, ...base } : prev));
      }
      // Converge anyway, unawaited: the restored values are the ones this tab
      // last saw, and only a read can show a field someone else moved. The row on
      // screen is already correct, so nothing waits for it.
      void refreshSessionRow();
    },
    [refreshSessionRow, applyLocalSession],
  );

  // One writer per field group, not one per row. A writer serializes and
  // coalesces per key and ENDS the burst on failure, so its key must name exactly
  // the fields that share a fate — see ``bySessionWriteGroup``. Sharing one key
  // let a refused rename drop a route pick that had never been sent, and revert
  // it. They share the sender: the request is the same PATCH either way, and the
  // server writes only the columns it was given.
  // Whether a refused request takes the write behind it down with it is decided by
  // the group that owns those fields, from the two payloads' relation — never
  // assumed for the key as a whole (a model click behind a refused model click
  // overwrites the very field that failed).
  const patchStandsAlone = sessionPatchWriteStandsAlone<WorkbenchSession>;

  const { write: writeRoutePatch, isSaving: isRoutePatchSaving } = useCoalescedWrite<SessionPatchWrite>(
    'session-route',
    sendSessionPatch,
    {
      merge: mergeSessionPatch,
      standsAlone: patchStandsAlone,
      onSettled: useCallback(
        (patchedId: string, committed: boolean) => settleSessionPatch(patchedId, committed, 'route'),
        [settleSessionPatch],
      ),
    },
  );
  const { write: writeMetaPatch, isSaving: isMetaPatchSaving } = useCoalescedWrite<SessionPatchWrite>(
    'session-meta',
    sendSessionPatch,
    {
      merge: mergeSessionPatch,
      standsAlone: patchStandsAlone,
      onSettled: useCallback(
        (patchedId: string, committed: boolean) => settleSessionPatch(patchedId, committed, 'meta'),
        [settleSessionPatch],
      ),
    },
  );
  const sessionPatchWriters = useMemo(
    () => ({ route: writeRoutePatch, meta: writeMetaPatch }) as Record<SessionWriteGroup, typeof writeRoutePatch>,
    [writeRoutePatch, writeMetaPatch],
  );

  // ── Converging on a terminal archive this tab missed ────────────────────────
  //
  // A backgrounded / offline tab can miss the archive SSE for a session that
  // already has a native_session_id, and the recovery row read still needs to
  // run on every reconnect/focus — so a 409 ``session_archived`` from
  // the FIRST write the user attempts is the only point at which this tab learns
  // the truth. Whichever write that is: sending, renaming, re-routing the agent,
  // forking a quote out, or any Show Page mutation. Converging per-verb is what
  // produced the same review finding three rounds running, so the fact is applied
  // ONCE here and the verbs just report their own message.
  //
  // Patch first, reload second: the 409 IS the server's answer, and this is
  // precisely the tab whose connectivity is in doubt, so a ``getSession`` that
  // fails must not leave the chat writable. Patching ``status`` flips ``readOnly``,
  // which disables the composer and withdraws every other mutating control; the
  // authoritative refresh then follows, best-effort, for the rest of the frozen row.
  const convergeSessionArchived = useCallback(
    (archivedSessionId: string) => {
      // A late response for a chat the user already left must not stamp its
      // archive onto the chat now mounted (markSessionArchived guards the row
      // identity too; this also skips the needless refresh).
      if (archivedSessionId !== sessionIdRef.current) return;
      showPageRequestRef.current += 1;
      setShowPageBusy(false);
      writeChatViewMode(archivedSessionId, 'chat');
      sessionRowRefreshGateRef.current.invalidate();
      installServerSession((prev) => markSessionArchived(prev, archivedSessionId));
      void refreshSessionRow();
    },
    [refreshSessionRow, installServerSession],
  );

  // Every write that goes through the shared JSON helpers (updateSession,
  // forkSession, ensureShowPage, Show Page access / availability / icon
  // mutations …) reports its archived 409 through this one API-layer
  // subscription, including the ones issued by components this page owns rather
  // than by the page itself. ``sendMessage`` is the exception by construction: it
  // uses a raw ``apiFetch`` so it can read ``queued``/``already_answered`` off a
  // non-2xx-aware response, so it reports the terminal state back through the
  // ApiContext converger explicitly.
  useEffect(() => api.onSessionArchived(convergeSessionArchived), [api, convergeSessionArchived]);

  useEffect(() => {
    oldestLoadedIdRef.current = messages[0]?.id ?? null;
    newestLoadedIdRef.current = messages[messages.length - 1]?.id ?? null;
    // Finish a pinned oldest-trim against the COMMITTED transcript. The flag is
    // only set when rows were actually dropped while following the tail, so older
    // rows certainly remain on the server: re-point the older cursor at the new
    // oldest (paging invariant olderCursor === messages[0].id; before_id is
    // exclusive). Idempotent under a double-invoked updater. The newest-side trim
    // (scrolled up) instead detaches the tail synchronously at the ingest point,
    // so there is no deferred historical flip to reconcile here.
    if (trimmedOldestRef.current) {
      trimmedOldestRef.current = false;
      setOlderCursor(messages[0]?.id ?? null);
    }
  }, [messages]);

  // Reconcile against durable storage after a window where ``message.new`` could
  // have been missed — the SSE broker is an in-memory fan-out with no replay, so
  // a reconnect or a backgrounded mobile tab can drop events while the reply is
  // safely in SQLite. Re-fetches the RECENT WINDOW (not just rows after a cursor)
  // and merges (deduped), so a missed EARLIER row — a flushed queued prompt, or a
  // prompt sent from another tab — is recovered even if a later row already
  // arrived; a cursor-after query would skip past the gap forever (Codex P2).
  // Does NOT touch ``working``: ``turn.end`` is the authoritative end signal, and
  // clearing on a fetched (possibly older) result could hide Stop on a newer
  // queued turn that is still in flight (Codex P2). Cheap + idempotent.
  const reconcile = useCallback(async ({ force = false }: { force?: boolean } = {}) => {
    if (!sessionId) return;
    if (historicalWindowRef.current && !force) return;
    // Reader scrolled up in an already-capped window: don't recover tail rows they
    // aren't looking at into the DOM — detach the live tail so jump-to-latest
    // reloads it. Synchronous flip (not via the [messages] effect) so the same
    // commit gates mark-read. Bounds repeated-gap growth: once historical, this
    // early-returns above. Mirrors the onMessageNew ingest policy.
    if (
      !force &&
      !followingTailRef.current &&
      messagesRef.current.length >= MAX_RETAINED_MESSAGES
    ) {
      setHistoricalWindow(true);
      return;
    }
    const claimTranscriptSnapshot = beginTranscriptSnapshotRead(sessionId);
    try {
      // tail: the RECENT window (not the oldest page), so a missed latest row in
      // a long chat is actually recovered (Codex P2).
      const res = await api.listSessionMessages(sessionId, { limit: 50, tail: true, cache: false });
      if (!claimTranscriptSnapshot()) return;
      const fresh = res.messages.filter(isTranscriptMessage);
      setMessages((prev) => {
        // The tail endpoint includes the one active claimed projection, if any,
        // so every successful recovery read is authoritative for projection
        // replacement/removal even when turn.end was missed.
        const reconciled = reconcileWorkbenchClaimedDeliveries(prev, fresh);
        if (historicalWindowRef.current) return reconciled;
        const merged = mergeById(reconciled, fresh);
        // Following the tail: keep the window capped. A gap larger than the tail
        // fetch, recovered here, would otherwise blow past the cap until the next
        // live append. Drop the oldest and re-point the cursor below.
        if (followingTailRef.current && merged.length > MAX_RETAINED_MESSAGES) {
          trimmedOldestRef.current = true;
          return merged.slice(merged.length - MAX_RETAINED_MESSAGES);
        }
        return merged;
      });
      if (historicalWindowRef.current) return;
      if (fresh.length) {
        const tailOldest = fresh[0];
        const previousOldestId = oldestLoadedIdRef.current;
        const previousNewest = messagesRef.current[messagesRef.current.length - 1];
        if (
          !previousOldestId ||
          !previousNewest ||
          isTranscriptWindowDisjoint(previousNewest, tailOldest)
        ) {
          setOlderCursor(res.next_before_id ?? null);
        }
      }
    } catch {
      /* keep the current transcript; the next reconnect retries */
    }
    // Resync activity too: an SSE gap can drop the terminal/turn.end, so rebuild
    // settled groups from storage (a recovered turn gets its chip; a still-running
    // turn keeps/re-hydrates its card). Coalesced + no-op when the toggle is off.
    scheduleActivityRefresh();
  }, [api, sessionId, scheduleActivityRefresh, beginTranscriptSnapshotRead]);

  // The send-while-busy queue (pending messages shown above the composer).
  // Re-fetched on mount + on every ``queue.updated`` (enqueue / flush / remove).
  // A queue read began after a send was queued and its queue is now on screen.
  // If it lists the send, the strip shows it, so the pending row ends in this
  // render. If not, a turn took it, and it shows in the transcript only once a
  // read of it that begins now lands (beginTranscriptSnapshotRead).
  const showQueuedSends = useCallback((requestSessionId: string, queueRead: number, queued: WorkbenchMessage[]) => {
    let readTranscript = false;
    for (const [clientId, sent] of queuedSendsRef.current) {
      if (sent.sessionId !== requestSessionId || sent.afterTranscriptRead !== null) continue;
      if (queueRead <= sent.afterQueueRead) continue;
      if (queued.some((row) => row.id === sent.deliveryId)) {
        queuedSendsRef.current.delete(clientId);
        settlePendingSend(clientId);
      } else {
        queuedSendsRef.current.set(clientId, { ...sent, afterTranscriptRead: transcriptReadGenerationRef.current });
        readTranscript = true;
      }
    }
    if (readTranscript) void reconcile({ force: true });
  }, [settlePendingSend, reconcile]);

  const refreshQueue = useCallback(async (isCurrentRequest?: () => boolean) => {
    if (!sessionId || !capabilities.can_chat) return null;
    const claimQueueSnapshot = beginQueueSnapshotRead(sessionId);
    const queueRead = queueReadGenerationRef.current;
    try {
      const res = await api.listSessionQueue(sessionId, { cache: false });
      if (isCurrentRequest && !isCurrentRequest()) return null;
      if (sessionId !== sessionIdRef.current) return null; // switched chats mid-fetch
      if (!claimQueueSnapshot()) return null;
      const queued = res.queued ?? [];
      setQueue(queued);
      showQueuedSends(sessionId, queueRead, queued);
      return queued;
    } catch {
      /* leave the last-known queue; the next queue.updated refetches */
      return null;
    }
  }, [api, beginQueueSnapshotRead, capabilities.can_chat, sessionId, showQueuedSends]);

  // Prepend an older page, keeping the retained window bounded. Paging up only
  // fires while scrolled to the top (not pinned), so the newest overflow goes:
  // those rows sit far BELOW the viewport, and the scroll anchor tracks the TOP
  // visible row, so removing them can't shift the reader. ``drop``: rows the
  // page takes the place of. The live tail is detached SYNCHRONOUSLY when the
  // window will exceed the cap (not via the [messages] effect), so the same
  // commit that hides the tail also gates mark-read, keeping an unseen trimmed
  // reply unread; jump-to-latest reloads the tail.
  const prependOlder = useCallback((older: WorkbenchMessage[], drop: (row: WorkbenchMessage) => boolean = () => false) => {
    const ids = new Set(messagesRef.current.filter((row) => !drop(row)).map((row) => row.id));
    for (const row of older) ids.add(row.id);
    const willDetachTail = ids.size > MAX_RETAINED_MESSAGES;
    setMessages((prev) => {
      const merged = mergeById(prev.filter((row) => !drop(row)), older);
      return merged.length > MAX_RETAINED_MESSAGES ? merged.slice(0, MAX_RETAINED_MESSAGES) : merged;
    });
    if (willDetachTail) setHistoricalWindow(true);
  }, []);

  // The bootstrap again, for a chat reading what this device saved: the only way
  // past the end of saved history is the server (set once ``refresh`` exists).
  const retryBootstrapRef = useRef<() => void>(() => {});

  // Returns false only when no older page could be shown (the server could not
  // answer and the device holds nothing more joined to the head), so the
  // transcript scroller can re-arm and let a later scroll retry; true for
  // success / no-op / stale session.
  const loadOlderMessages = useCallback(async (whenSettled?: () => Promise<void>): Promise<boolean> => {
    if (!sessionId || !olderCursor || loadingOlderRef.current) return true;
    // A painted cursor pages from a window the bootstrap is about to replace,
    // unless that bootstrap could not reach the server: then what this device
    // saved is all there is to read.
    const painted = isChatSnapshotPainted();
    if (painted && offlineSessionIdRef.current !== sessionId) return true;
    loadingOlderRef.current = true;
    setLoadingOlder(true);
    try {
      // The rows this device holds just above the head, joined to it, show at
      // once; online, the server's page for the same stretch then replaces them
      // (docs/plans/local-sync-store.md section 4.3).
      const head = messagesRef.current[0];
      const generation = committedTranscriptReadGenerationRef.current;
      // Rows go in above the reader only while the transcript is at rest (the
      // Transcript's ``whenSettled``); the reads themselves never wait. Whatever
      // landed meanwhile still decides whether they go in at all.
      const settled = async () => {
        if (whenSettled) await whenSettled();
        return sessionId === sessionIdRef.current
          && committedTranscriptReadGenerationRef.current === generation
          && isChatSnapshotPainted() === painted;
      };
      // Start the server page read immediately in parallel with IndexedDB and
      // momentum-settle waits when online (not reading from an offline painted
      // snapshot), so paging never pays a serial IDB + settle + network waterfall.
      type ServerPageResult =
        | { ok: true; value: Awaited<ReturnType<typeof api.listSessionMessages>> }
        | { ok: false; error: unknown };
      const serverRead: Promise<ServerPageResult> | null = !painted
        ? api.listSessionMessages(sessionId, { limit: OLDER_PAGE_SIZE, beforeId: olderCursor }).then(
            (value) => ({ ok: true as const, value }),
            (error: unknown) => ({ ok: false as const, error }),
          )
        : null;
      const local = head && head.id === olderCursor ? await readLocalStoreOlder(sessionId, head, OLDER_PAGE_SIZE) : null;
      if (sessionId !== sessionIdRef.current) return true; // switched chats mid-read
      // A live window landed while the store answered (the bootstrap after a
      // reconnect): this page was read for the window it replaced.
      if (committedTranscriptReadGenerationRef.current !== generation || isChatSnapshotPainted() !== painted) return true;
      const saved = (local?.messages ?? []).filter(isTranscriptMessage);
      if (saved.length) {
        if (!(await settled())) return true;
        // While painted, they leave when its bootstrap lands.
        if (painted) for (const row of saved) savedRowsRef.current.add(row);
        prependOlder(saved);
      }
      // What the device can say when the server cannot: more saved rows to page
      // through, the start of history, or a gap the marker shows.
      const fromDevice = (): boolean => {
        if (local?.startReached) {
          setOlderCursor(null);
          setHistoryGap(false);
          return true;
        }
        if (saved.length) setOlderCursor(saved[0].id);
        if (local?.moreStored) {
          setHistoryGap(false);
          return true;
        }
        setHistoryGap(true);
        return false;
      };
      if (painted || !serverRead) {
        const more = fromDevice();
        // At the end of what is saved, the bootstrap that could not answer is the
        // way past it: try it again (it replaces everything shown when it lands).
        if (!more) retryBootstrapRef.current();
        return more;
      }
      const serverResult = await serverRead;
      if (!serverResult.ok) {
        const error = serverResult.error;
        if (sessionId !== sessionIdRef.current) return true;
        if (serverUnreachable(error)) return fromDevice();
        // The server answered with a refusal: the saved rows shown ahead of it go,
        // and the rows it was asked about are its call.
        if (saved.length) {
          // Waited for rest: the chat may have changed meanwhile, and nothing
          // here may touch the one that replaced it.
          if (!(await settled())) return true;
          const shown = new Set(saved);
          setMessages((prev) => prev.filter((row) => !shown.has(row)));
        }
        setHistoryGap(false);
        return false;
      }
      const res = serverResult.value;
      if (sessionId !== sessionIdRef.current) return true; // switched chats mid-fetch
      const older = res.messages.filter(isTranscriptMessage);
      // The server's page speaks for the stretch the saved rows showed: its rows
      // take their place, in their current version, and a saved row it did not
      // return is no longer there. A row the stream updated since is a newer
      // object and stays. Rows keep their id, so the row the reader is on stays put.
      const shown = new Set(saved);
      if (older.length || shown.size) {
        if (!(await settled())) return true;
        prependOlder(older, (row) => shown.has(row));
      }
      setOlderCursor(res.next_before_id ?? null);
      setHistoryGap(false);
      return true;
    } finally {
      if (sessionId === sessionIdRef.current) {
        loadingOlderRef.current = false;
        setLoadingOlder(false);
      }
    }
  }, [api, olderCursor, sessionId, isChatSnapshotPainted, prependOlder]);

  const cancelFindForSendRef = useRef<(() => void) | null>(null);

  const reloadLatestMessages = useCallback(
    async (options?: ReloadLatestWindowOptions): Promise<boolean> => {
      if (!sessionId) return false;
      // Non-Find callers (Jump to latest, send, retry, deep-link) take ownership of the
      // live tail: retire any pending Find or unread around_id work immediately.
      if (!options?.isCancelled) {
        cancelFindForSendRef.current?.();
        cancelPendingUnreadJump();
      }
      const claimTranscriptSnapshot = beginTranscriptSnapshotRead(sessionId);
      try {
        const restored = await loadRestoredLatestWindow(
          api,
          sessionId,
          options?.preserveWindow,
          MAX_RETAINED_MESSAGES,
        );
        if (!restored || options?.isCancelled?.()) return false;
        if (!claimTranscriptSnapshot()) return false;
        setMessages(restored.messages);
        setOlderCursor(restored.nextBeforeId);
        setHistoricalWindow(restored.historicalWindow);
        deepLinkWindowHandledRef.current = restored.historicalWindow;
        // Returning to the live tail from a historical window: activity ingestion was
        // suppressed while scrolled away, so resync groups from storage — a turn that
        // finished in history still gets its chip without a full reload.
        if (!restored.historicalWindow) {
          scheduleActivityRefresh();
        }
        return true;
      } catch {
        return false;
      }
    },
    [api, sessionId, scheduleActivityRefresh, beginTranscriptSnapshotRead, cancelPendingUnreadJump],
  );

  const cancelPendingDraftSave = useCallback((targetSessionId: string) => {
    if (draftPendingRef.current?.sessionId !== targetSessionId) return;
    if (draftTimerRef.current) {
      window.clearTimeout(draftTimerRef.current);
      draftTimerRef.current = null;
    }
    draftPendingRef.current = null;
  }, []);

  // Cache every edit synchronously so navigation, a tab close, or a disconnected
  // network cannot lose it. Cloud persistence remains debounced and serialized.
  const onDraftChange = useCallback(
    (text: string) => {
      if (!sessionId) return;
      api.cacheSessionDraft(sessionId, text);
      // Tag the pending save with THIS session so the timer (and the
      // session-change flush) save to the right session even if the user has
      // since navigated away.
      draftPendingRef.current = { sessionId, text };
      if (draftTimerRef.current) window.clearTimeout(draftTimerRef.current);
      draftTimerRef.current = window.setTimeout(() => {
        const pending = draftPendingRef.current;
        draftPendingRef.current = null;
        draftTimerRef.current = null;
        if (pending) void api.setSessionDraft(pending.sessionId, pending.text);
      }, 600);
    },
    [api, sessionId],
  );

  // Flush a still-pending draft for the session we're leaving, so switching
  // chats within the debounce window doesn't drop it (Codex P2). Runs on
  // sessionId change + unmount.
  useEffect(() => {
    return () => {
      if (draftTimerRef.current) {
        window.clearTimeout(draftTimerRef.current);
        draftTimerRef.current = null;
      }
      const pending = draftPendingRef.current;
      draftPendingRef.current = null;
      if (pending) void api.setSessionDraft(pending.sessionId, pending.text);
    };
  }, [sessionId, api]);

  // Sends an earlier page never saw answered (lib/unacknowledgedSends). Once this
  // chat's first live read shows what the instance holds, a message it received
  // (its client id on a transcript or queue row) is left alone, and one it did not
  // goes back into the composer as a draft, never sent again by itself. Should the
  // conversation show a restored one after all (the instance took that send after
  // this read), the composer gives it back up unless the reader has changed it.
  type RestorePass = {
    sessionId: string;
    /** Restored here, until the conversation shows them or the page moves on. */
    sends: Map<string, UnacknowledgedSend>;
    running: boolean;
    /** The composer refused one (busy sending, voice owns the draft), or the page
     *  moved on meanwhile: try again shortly, or on the next change. */
    retry: boolean;
    /** Sends already looked for through older history and not found there: a
     *  retry reads only the instance's latest rows and queue for them. */
    unheld: Set<string>;
    /** Restored sends the live stream has brought since, drawn or not (an older stretch on screen draws none). */
    streamed: Set<string>;
    /** The one scheduled retry, and how many reads in a row have failed (its backoff). */
    timer: number | null;
    failures: number;
  };
  const restorePassRef = useRef<RestorePass | null>(null);
  const [restoreRetry, setRestoreRetry] = useState(0);
  // What the transcript and the queue last showed, by client id: a pass reads it
  // after its asynchronous checks, and every later change runs this effect again.
  const heldClientIdsRef = useRef<{ sessionId: string; ids: Set<string> } | null>(null);
  // The reader as the page last committed it, for a pass that resumes after its check.
  const restoreReaderRef = useRef({ principal: readerPrincipal ?? null, provisional: readerProvisional });
  useEffect(() => {
    restoreReaderRef.current = { principal: readerPrincipal ?? null, provisional: readerProvisional };
    if (!sessionId || hydratedTranscriptSessionId !== sessionId || !writable) return;
    let pass = restorePassRef.current;
    // Steady-state fast path: once this session's initial unacknowledged-send
    // check has finished with nothing to restore or retry, avoid scanning all
    // 300 messages on every subsequent message/queue update.
    if (pass?.sessionId === sessionId && pass.sends.size === 0 && !pass.retry && !pass.running) {
      return;
    }
    const held = new Set<string>();
    for (const row of messages) {
      const clientId = clientMessageIdOf(row);
      if (clientId) held.add(clientId);
    }
    for (const row of queue) {
      const clientId = clientMessageIdOf(row);
      if (clientId) held.add(clientId);
    }
    heldClientIdsRef.current = { sessionId, ids: held };
    if (!composerRef.current) return;
    if (pass?.sessionId === sessionId) {
      for (const clientId of pass.streamed) held.add(clientId);
      for (const [clientId, send] of pass.sends) {
        if (!held.has(clientId)) continue;
        // Voice owning the draft, say: look again once it is free.
        if (!composerRef.current.canRestoreUnsent()) {
          const waiting = pass;
          if (waiting.timer === null) {
            waiting.timer = window.setTimeout(() => {
              waiting.timer = null;
              setRestoreRetry((n) => n + 1);
            }, RESTORE_RETRY_MS);
          }
          continue;
        }
        pass.sends.delete(clientId);
        pass.streamed.delete(clientId);
        composerRef.current.withdrawUnsent(send);
      }
      if (!pass.retry || pass.running) return;
    }
    // Records are kept per reader, and only a reader the instance has confirmed
    // may get one back: a replayed boot session may name the last one.
    const principal = readerPrincipal ?? null;
    if (!principal || readerProvisional) return;
    if (pass?.sessionId !== sessionId) {
      if (pass?.timer != null) window.clearTimeout(pass.timer);
      pass = { sessionId, sends: new Map(), streamed: new Set(), running: false, retry: false, unheld: new Set(), timer: null, failures: 0 };
      restorePassRef.current = pass;
    }
    const current = pass;
    current.running = true;
    current.retry = false;
    // The page may have moved to another chat or reader during a check.
    const stale = () => {
      const reader = restoreReaderRef.current;
      return restorePassRef.current !== current || !composerRef.current
        || heldClientIdsRef.current?.sessionId !== sessionId || sessionIdRef.current !== sessionId
        || reader.principal !== principal || reader.provisional;
    };
    // One timer per pass; after failed reads it waits longer each time.
    const tryAgain = () => {
      if (restorePassRef.current !== current) return;
      current.retry = true;
      if (current.timer !== null) return;
      const delay = Math.min(RESTORE_RETRY_MS * 2 ** current.failures, RESTORE_RETRY_MAX_MS);
      current.timer = window.setTimeout(() => {
        current.timer = null;
        setRestoreRetry((n) => n + 1);
      }, delay);
    };
    void (async () => {
      try {
        const unsent = (await unacknowledgedSends(sessionId)).filter((send) => {
          if (send.principal === principal) return true;
          // Another reader's never comes back.
          forgetUnacknowledgedSend(sessionId, send.clientId);
          return false;
        });
        if (unsent.length === 0) return;
        if (stale()) return tryAgain();
        // While the composer cannot take a message (voice owns the draft), wait for
        // it here, without asking the instance anything.
        if (!composerRef.current!.canRestoreUnsent()) return tryAgain();
        // Whether the instance holds a send is read from the instance, not from the
        // window on screen (a deep link may show an older stretch): its latest rows
        // and queue, every pass, then older pages back to a little before the oldest
        // send (the device's clock may differ from the instance's), once per send.
        const shown = new Set(heldClientIdsRef.current!.ids);
        const unmatched = unsent.filter((send) => !shown.has(send.clientId));
        const unread = unmatched.filter((send) => !current.unheld.has(send.clientId));
        if (unmatched.length > 0) {
          const note = (rows: WorkbenchMessage[]) => {
            for (const row of rows) {
              const clientId = clientMessageIdOf(row);
              if (clientId) shown.add(clientId);
            }
          };
          const [tail, queued] = await Promise.all([
            api.listSessionMessages(sessionId, { tail: true, limit: OLDER_PAGE_SIZE, cache: false }),
            api.listSessionQueue(sessionId, { cache: false }),
          ]);
          if (stale()) return tryAgain();
          note(tail.messages);
          note(queued.queued ?? []);
          const since = Math.min(...unread.map((send) => send.sentAt)) - RESTORE_CLOCK_SKEW_MS;
          let cursor = unread.length > 0 ? tail.next_before_id ?? null : null;
          let oldest = tail.messages[0];
          for (let page = 0; cursor && page < RESTORE_MAX_OLDER_PAGES; page += 1) {
            if (unread.every((send) => shown.has(send.clientId))) break;
            if (!oldest || Date.parse(oldest.created_at) < since) break;
            const older = await api.listSessionMessages(sessionId, { beforeId: cursor, limit: OLDER_PAGE_SIZE, cache: false });
            if (stale()) return tryAgain();
            note(older.messages);
            cursor = older.next_before_id ?? null;
            oldest = older.messages[0];
          }
          current.failures = 0;
          for (const send of unread) if (!shown.has(send.clientId)) current.unheld.add(send.clientId);
        }
        // Given back by one page only: other tabs may be deciding on the same records.
        const checked = new Map(unsent.map((send) => [send.clientId, send]));
        await claimUnacknowledgedSends(sessionId, (stored) => {
          const send = checked.get(stored.clientId);
          if (!send) return false;
          for (const id of heldClientIdsRef.current?.ids ?? []) shown.add(id);
          // One the instance holds is already in the conversation.
          if (shown.has(send.clientId)) return true;
          if (stale()) {
            tryAgain();
            return false;
          }
          if (!composerRef.current!.restoreUnsent(stored)) {
            tryAgain();
            return false;
          }
          current.sends.set(stored.clientId, stored);
          return true;
        });
      } catch {
        // The instance could not be read: whether it holds the send is not known yet.
        current.failures += 1;
        tryAgain();
      } finally {
        current.running = false;
      }
    })();
  }, [sessionId, hydratedTranscriptSessionId, writable, messages, queue, readerPrincipal, readerProvisional, restoreRetry, api]);

  // The fire-and-forget turn survives browser disconnects, so a freshly loaded /
  // reconnected page asks the controller whether a turn is still in flight and
  // restores the working/Stop state to match (Codex P2). Authoritative in BOTH
  // directions: sets Stop when a turn is live, and clears a stale Stop (a
  // ``turn.end`` we missed while the socket was down) when the controller reports
  // idle — guarded so it can't drop a turn that's genuinely starting.
  const syncTurnState = useCallback(async (options?: { quiet?: boolean }) => {
    if (!sessionId) return;
    const epochAtRequest = turnEpochRef.current;
    const request = ++turnStateRequestRef.current;
    try {
      const res = await api.getTurnState(sessionId, { handleError: !options?.quiet });
      if (sessionId !== sessionIdRef.current
        || turnEpochRef.current !== epochAtRequest
        || request !== turnStateRequestRef.current) return;
      if (res.foreground === 'unknown') return;
      turnKnownRef.current = true;
      if (res.foreground === 'running') {
        // markWorking (not setWorking): bump the epoch + timestamp so an OLDER
        // overlapping sync whose idle response lands AFTER this one can't clear
        // the Stop we just confirmed live — its captured epoch is now stale (P2).
        markWorking();
        backgroundActivitySigRef.current = backgroundActivitySignature(res);
        setRuntimeState(res);
        scheduleActivityRefresh();
        return;
      }
      // Idle snapshot — clear the stale indicator, but only when it's safe:
      //  (1) no turn STARTED while this request was in flight (epoch unchanged) —
      //      otherwise we'd stomp a turn.start that raced our idle reading;
      //  (2) we're past the post-send registration grace — a turn we just sent may
      //      not be in the controller's in-flight map yet, making this idle a
      //      false negative.
      const sinceSet = Date.now() - workingSetAtRef.current;
      // Idle cannot carry live recovery, even inside the optimistic send grace.
      backgroundActivitySigRef.current = backgroundActivitySignature(res);
      setRuntimeState({ ...res, model_recovery: [] });
      if (sinceSet > WORKING_SETTLE_GRACE_MS) {
        const previousForeground = activityForegroundRef.current;
        const recoveredDroppedTurnEnd = workingRef.current;
        if (recoveredDroppedTurnEnd) turnEpochRef.current += 1;
        activityForegroundRef.current = 'idle';
        workingRef.current = false;
        setWorking(false);
        // Agent Activity: the idle poll recovering a dropped terminal/turn.end is a
        // FIFTH settle signal (same contract as terminal message.new / turn.end /
        // reconnect / visibility) — mark the generation settled and rebuild from
        // storage so the finished turn gets its chip and the stale buffer clears.
        // Skip the summary refetch on steady idle ticks when nothing changed since
        // the last successful (or already in-flight) idle summary read.
        if (showAgentActivityRef.current) {
          const currentIdleMarker: IdleActivitySummaryMarker = {
            sessionId,
            turnEpoch: turnEpochRef.current,
            liveGen: liveStateRef.current.gen,
            recoverySeq: activityRecoverySeqRef.current,
            backgroundSig: backgroundActivitySigRef.current,
          };
          const unchangedIdle =
            eventStreamConnectedRef.current
            && previousForeground === 'idle'
            && !recoveredDroppedTurnEnd
            && !res.recovered_agent_status
            && liveStateRef.current.rows.length === 0
            && (
              sameIdleActivitySummaryMarker(lastIdleActivitySummaryRef.current, currentIdleMarker)
              || sameIdleActivitySummaryMarker(inFlightIdleActivitySummaryRef.current, currentIdleMarker)
            );
          if (!unchangedIdle) {
            dispatchLive({ type: 'settle' });
            scheduleActivityRefresh();
          }
        }
        if (recoveredDroppedTurnEnd) void refreshSessionRow();
      } else if (graceResyncRef.current === null) {
        // Idle INSIDE the grace: either the registration gap (don't clear) or a
        // quick turn that already finished and whose turn.end we missed (a
        // backgrounded tab). Re-check once the grace expires so the latter clears
        // instead of waiting out the next reconcile poll. One pending retry at a time.
        graceResyncRef.current = window.setTimeout(() => {
          graceResyncRef.current = null;
          syncTurnStateRef.current?.();
        }, WORKING_SETTLE_GRACE_MS - sinceSet + 50);
      }
    } catch {
      /* controller unreachable — leave the indicator as-is */
    }
  }, [api, sessionId, markWorking, dispatchLive, scheduleActivityRefresh, refreshSessionRow]);

  // Keep a ref to the latest syncTurnState so the grace-resync timer can call the
  // current closure without baking it into a dependency cycle.
  useEffect(() => {
    syncTurnStateRef.current = syncTurnState;
  }, [syncTurnState]);

  const refresh = useCallback(async () => {
    if (!sessionId) return;
    const requestGeneration = ++bootstrapRequestGenerationRef.current;
    const claimTranscriptSnapshot = beginTranscriptSnapshotRead(sessionId);
    const chatSnapshotRead = beginChatSnapshotBootstrap(sessionId);
    const requestIsCurrent = () => (
      sessionId === sessionIdRef.current
      && requestGeneration === bootstrapRequestGenerationRef.current
    );
    setLoading(true);
    setError(null);
    setFailedBootstrapSessionId((current) => current === sessionId ? null : current);
    try {
      // This component is reused across chat routes. A visibility click from the
      // previous route must settle before the next bootstrap reads global config,
      // otherwise the new chat can reinstall the pre-click value.
      await api.waitForAgentActivityConfigMutations();
      if (!requestIsCurrent()) return;
      const activityVisibilityRequest = agentActivityVisibilityRequestRef.current;
      // Initial chat open needs the same recent tail window, queue, draft,
      // route/config state, and current turn state. Fetch them as one bootstrap
      // payload so remote links don't pay a tunnel round-trip per widget.
      const bootstrapIsCurrent = await sessionRowRefreshGateRef.current.begin();
      const epochAtRequest = turnEpochRef.current;
      const claimQueueSnapshot = beginQueueSnapshotRead(sessionId);
      const queueRead = queueReadGenerationRef.current;
      // When Agent Activity is already known to be enabled (e.g., switching
      // between chats), start the durable activity summary read in parallel
      // with bootstrap so session switching never pays a 2-RTT serial waterfall.
      // Capture freshness markers at issuance so any SSE settle or newer fetch
      // during a slow bootstrap supersedes and discards this prefetch cleanly.
      let prefetchedActivity: PrefetchedActivitySummary | null = null;
      if (showAgentActivityRef.current) {
        const fetchSeq = ++activitySummaryFetchSeqRef.current;
        const promise = api.getSessionActivity(sessionId);
        // Attach a no-op rejection handler so an early bailout (cancelled route,
        // bootstrap failure, or global toggle turned off elsewhere) never surfaces
        // an unhandled promise rejection.
        void promise.catch(() => undefined);
        prefetchedActivity = {
          sessionId,
          promise,
          fetchSeq,
          turnEpoch: epochAtRequest,
          recoverySeq: activityRecoverySeqRef.current,
          liveGen: liveStateRef.current.gen,
          backgroundSig: backgroundActivitySigRef.current,
        };
      }
      const bootstrap = await api.getSessionBootstrap(sessionId);
      // Drop a response if the user switched chats or a newer bootstrap for
      // this route began while it was in flight.
      if (!requestIsCurrent()) return;
      // A write still in flight for this session outranks the row the bootstrap
      // answers with: opening this chat again is not a reason to show the route the
      // user has already clicked past. ``installServerSession`` re-applies it.
      const bootstrapRow = bootstrap.session;
      const rowFromSnapshot = rowFromSnapshotRef.current;
      rowFromSnapshotRef.current = false;
      if (bootstrapIsCurrent()) {
        installServerSession(bootstrapRow);
      } else {
        // A newer turn-end/activity read won the row race. Preserve its row if
        // it landed, but keep this successful bootstrap as the fallback while a
        // cold-page recovery is pending or if both bounded attempts fail. A row
        // painted from the snapshot is no newer read: the bootstrap replaces it.
        installServerSession((current) => (rowFromSnapshot ? bootstrapRow : sessionRowWithBootstrapFallback(
          current,
          sessionId,
          bootstrapRow,
        )));
        void refreshSessionRow();
      }
      // Capability comes from the bootstrap payload, not the session-row race
      // above — set it unconditionally so a lost row race can't strand the
      // composer disabled for a member who can chat.
      setSessionCanChat(Boolean(bootstrap.capabilities?.can_chat));
      bootstrapAnsweredRef.current = true;
      setAgents(bootstrap.agents);
      setDefaultAgentName(bootstrap.default_agent_name);
      setMessageFontSize(normalizeChatMessageFontSize(bootstrap.config?.ui?.chat_message_font_size));
      const bootstrapActivityEnabled = Boolean(bootstrap.config?.ui?.show_agent_activity);
      const activityPreferenceIsCurrent = (
        activityVisibilityRequest === agentActivityVisibilityRequestRef.current
      );
      if (activityPreferenceIsCurrent) {
        setShowAgentActivity(bootstrapActivityEnabled);
        showAgentActivityRef.current = bootstrapActivityEnabled;
        confirmedAgentActivityVisibilityRef.current = bootstrapActivityEnabled;
      }
      const activityEnabled = activityPreferenceIsCurrent
        ? bootstrapActivityEnabled
        : showAgentActivityRef.current;
      // Default on: only an explicit ``false`` hides tool rows.
      setShowToolCalls(bootstrap.config?.ui?.show_tool_calls !== false);
      // Merge (not replace) so a row that arrived over the stream during the
      // load isn't clobbered; the session-change reset keeps prior sessions out.
      // Filtered like every other entry point: the transcript decides what it
      // shows by type, whatever a payload happens to contain. First paint is a
      // visibility decision too — unfiltered, a queued annotation opened the chat
      // as a delivered bubble *and* sat in the queue strip, the exact double
      // render the live path already rejects.
      const transcriptSnapshotIsCurrent = claimTranscriptSnapshot();
      if (transcriptSnapshotIsCurrent) {
        // After reading saved history offline, what was read from the store
        // leaves too: the bootstrap's window replaces it.
        const saved = offlineSessionIdRef.current === sessionId ? savedRowsRef.current : null;
        setMessages((prev) => mergeById(
          saved ? prev.filter((row) => !saved.has(row)) : prev,
          bootstrap.messages.filter(isTranscriptMessage),
        ));
        setOlderCursor(bootstrap.next_before_id ?? null);
        setHistoricalWindow(false);
      }
      if (visitUnreadCapturedSessionRef.current !== sessionId) {
        visitUnreadCapturedSessionRef.current = sessionId;
        const canMarkRead = Boolean(bootstrap.capabilities?.can_chat);
        const unreadCount = canMarkRead && typeof bootstrap.unread_count === 'number' && bootstrap.unread_count > 0
          ? bootstrap.unread_count
          : 0;
        const firstUnreadId = canMarkRead
          && unreadCount > 0
          && typeof bootstrap.first_unread_message_id === 'string'
          && bootstrap.first_unread_message_id
          ? bootstrap.first_unread_message_id
          : null;
        if (firstUnreadId && unreadCount > 0) {
          setVisitUnread({ sessionId, firstUnreadMessageId: firstUnreadId, count: unreadCount });
          setBootstrapUnreadPendingClear(unreadCount);
        } else {
          setVisitUnread(null);
          setBootstrapUnreadPendingClear(0);
        }
      }
      setHydratedTranscriptSessionId(sessionId);
      setFailedBootstrapSessionId(null);
      if (claimQueueSnapshot()) {
        setQueue(bootstrap.queued ?? []);
        showQueuedSends(sessionId, queueRead, bootstrap.queued ?? []);
      }
      setInitialDraft(bootstrap.draft?.text ?? '');
      // Restore Stop for a turn that is still running (e.g. opened in another tab
      // or reloaded mid-turn). markWorking on the live branch so a racing
      // syncTurnState idle response can't clear it; an idle load is authoritative
      // for the fresh page, so clear directly (Codex P2).
      // Hydrate the transcript even if live lifecycle events outran this read,
      // but never reinstall an older Turn's working state or recovery snapshot.
      const bootstrapAppliedTurnState = epochAtRequest === turnEpochRef.current;
      if (bootstrapAppliedTurnState) {
        if (bootstrap.turn_state.foreground !== 'unknown') turnKnownRef.current = true;
        activityForegroundRef.current = bootstrap.turn_state.foreground;
        if (bootstrap.turn_state.foreground === 'running') markWorking();
        else if (bootstrap.turn_state.foreground === 'idle') {
          workingRef.current = false;
          setWorking(false);
        }
        backgroundActivitySigRef.current = backgroundActivitySignature(bootstrap.turn_state);
        setRuntimeState({
          ...bootstrap.turn_state,
          model_recovery: bootstrap.turn_state.foreground === 'running'
            ? bootstrap.turn_state.model_recovery : [],
        });
      }
      // A run seeded from the list that nothing live has confirmed (a running
      // answer would have, through ``markWorking``) ends with this answer: idle,
      // unknown, or a read from before a later lifecycle change.
      if (workingSeededRef.current) {
        workingSeededRef.current = false;
        workingRef.current = false;
        setWorking(false);
      }
      // Reconcile only after restoring the live generation above, so a recovered
      // running turn's history request is tagged with the generation it belongs to.
      if (activityEnabled) {
        // Only reuse the parallel prefetch if no lifecycle, recovery, or activity
        // fetch superseded it while bootstrap was in flight.
        const usablePrefetch =
          prefetchedActivity
          && bootstrapAppliedTurnState
          && prefetchedActivity.fetchSeq === activitySummaryFetchSeqRef.current
          && prefetchedActivity.recoverySeq === activityRecoverySeqRef.current
          && prefetchedActivity.liveGen === liveStateRef.current.gen
            ? {
                ...prefetchedActivity,
                turnEpoch: turnEpochRef.current,
                backgroundSig: backgroundActivitySigRef.current,
              }
            : undefined;
        scheduleActivityRefresh(false, usablePrefetch);
      } else {
        setActivityGroups([]);
      }
      chatSnapshotRead.commit();
      setOfflineSessionId(null);
      setHistoryGap(false);
    } catch (err) {
      // A superseded failure must not stamp an error onto the newer request's
      // loading state, even when both requests belong to the same route.
      // A saved chat may still be on its way from IndexedDB: the server failing
      // first must not decide it away.
      if (requestIsCurrent() && serverUnreachable(err) && !isSavedChatPainted()) await whenChatSnapshotRead();
      if (requestIsCurrent()) {
        // Only a saved conversation reads offline: a chat painted from the lists
        // alone has nothing more to show, so it fails as before.
        if (serverUnreachable(err) && isSavedChatPainted()) {
          // The server could not be reached, but it refused nothing: what this
          // device saved stays readable, and the bootstrap runs again once the
          // event stream reconnects. A run only the list said was going on is
          // not one anything confirmed.
          setOfflineSessionId(sessionId);
          if (workingSeededRef.current) {
            workingSeededRef.current = false;
            workingRef.current = false;
            setWorking(false);
          }
        } else {
          setError(errorMessage(err) ?? String(err));
          setFailedBootstrapSessionId(sessionId);
          setUnavailableSessionId(sessionUnavailable(err) ? sessionId : null);
          chatSnapshotRead.fail();
        }
      }
    } finally {
      // Same guard: a stale load finishing must not flip the latest request out
      // of its own loading state into a premature not-found / error view.
      if (requestIsCurrent()) setLoading(false);
    }
  }, [api, sessionId, markWorking, scheduleActivityRefresh, refreshSessionRow, beginTranscriptSnapshotRead, beginQueueSnapshotRead, installServerSession, beginChatSnapshotBootstrap, showQueuedSends, isSavedChatPainted, whenChatSnapshotRead, setOfflineSessionId]);
  useEffect(() => {
    retryBootstrapRef.current = () => { void refresh(); };
  }, [refresh]);

  // Clear per-session state the instant the session changes (React Router swaps
  // only :sessionId, reusing this instance), before the new session's
  // load/subscribe — so the previous conversation / queue / draft never leak in
  // and the merge in ``refresh`` only ever unions same-session rows. A layout
  // effect, ending with the conversation this document already holds for the
  // new route (useChatSnapshot ``paintKnown``): both land before the browser
  // paints, so a chat opened again shows itself in its first frame, never a
  // loading state.
  useLayoutEffect(() => {
    bootstrapRequestGenerationRef.current += 1;
    // Returning to the same session must not revive an earlier send's ownership.
    queueSendGenerationRef.current += 1;
    turnEpochRef.current += 1;
    // The gate is session-scoped. A PATCH for the previous chat may still be
    // pending after navigation, but it must never hold the new chat's bootstrap
    // or recovery reads hostage.
    sessionRowRefreshGateRef.current = createSessionRowRefreshGate();
    // Clear ``session`` too (not just messages/queue/draft): otherwise the header
    // keeps rendering the previous chat's title + agent picker until the new load
    // finishes, and a rename / agent change would patch() the STALE session.id
    // while the URL is already on the new chat (Codex P2). Nulling it shows the
    // loading state until refresh() resolves the new session.
    applyLocalSession(null);
    rowFromSnapshotRef.current = false;
    liveRowRouteRef.current = null;
    setSessionCanChat(false);
    liveMessageIdsRef.current = new Set();
    setMessages([]);
    setHydratedTranscriptSessionId(null);
    setFailedBootstrapSessionId(null);
    visitUnreadCapturedSessionRef.current = null;
    setVisitUnread(null);
    setBootstrapUnreadPendingClear(0);
    unreadJumpGenerationRef.current += 1;
    setUnreadJumpTarget(null);
    setUnreadJumpLoading(false);
    deepLinkWindowHandledRef.current = false;
    deepLinkWindowShownRef.current = null;
    setOlderCursor(null);
    setHistoricalWindow(false);
    oldestLoadedIdRef.current = null;
    newestLoadedIdRef.current = null;
    loadingOlderRef.current = false;
    setLoadingOlder(false);
    setHistoryGap(false);
    setOfflineSessionId(null);
    savedRowsRef.current = new WeakSet();
    // Reset the retained-window state so no stale trim signal or follow flag from
    // the previous chat leaks into the fresh one (the Transcript re-pins on open).
    followingTailRef.current = true;
    trimmedOldestRef.current = false;
    // Drop any pending jump/highlight so it can't fire against the new session.
    setJumpTarget(null);
    setHighlightedId(null);
    handledJumpRef.current = null;
    if (highlightTimerRef.current !== null) {
      window.clearTimeout(highlightTimerRef.current);
      highlightTimerRef.current = null;
    }
    workingSeededRef.current = false;
    turnKnownRef.current = false;
    workingRef.current = false;
    setWorking(false);
    const resetRuntime = emptyRuntimeState();
    backgroundActivitySigRef.current = backgroundActivitySignature(resetRuntime);
    setRuntimeState(resetRuntime);
    setQueue([]);
    setSendingQueueNow(false);
    setInitialDraft(sessionId ? api.getCachedSessionDraft(sessionId) : null);
    // Clear all Agent Activity state so the previous session's groups / live buffer
    // never leak into the new chat (refresh re-reads the toggle + summary).
    setActivityGroups([]);
    activityForegroundRef.current = 'unknown';
    // Keep generations monotonic across navigation, including A -> B -> A:
    // matching the Session id again must not admit A's earlier detail response.
    dispatchLive({ type: 'reset' });
    setActivityCardExpanded(false);
    setExpandedActivity({});
    setLoadingActivity({});
    setActivityError({});
    activityRefreshPendingRef.current = false;
    activityRefreshPendingPrefetchRef.current = null;
    lastIdleActivitySummaryRef.current = null;
    inFlightIdleActivitySummaryRef.current = null;
    if (activityRetryTimerRef.current !== null) {
      window.clearTimeout(activityRetryTimerRef.current);
      activityRetryTimerRef.current = null;
    }
    // Drop any pending grace-resync so it can't fire against the new session.
    if (graceResyncRef.current !== null) {
      window.clearTimeout(graceResyncRef.current);
      graceResyncRef.current = null;
    }
    paintKnownChatSnapshot();
  }, [api, sessionId, applyLocalSession, dispatchLive, paintKnownChatSnapshot]);

  // Persistent per-session subscription: append every transcript-visible
  // ``message.new`` for THIS session for as long as the page is open. An agent
  // ``result`` ends the working state (the turn produced its reply). Harness
  // turns (scheduled / watch) flow through here too — their prompt + reply both
  // appear without the user having sent anything.
  const hasSessionId = Boolean(sessionId);
  const workbenchEventsCallbacksRef = useLatestRef({
    appendMessage,
    reconcile,
    refresh,
    refreshQueue,
    syncTurnState,
    refreshSessionRow,
    markWorking,
    goBack,
    ingestActivityRow,
    scheduleActivityRefresh,
    dispatchLive,
    probeShowPageAccess,
    installServerSession,
  });

  useEffect(() => {
    if (!hasSessionId) return;
    // Whatever the stream could not deliver, read back from durable storage:
    // dropped message rows, the queue, whether a turn is still running, and a
    // native bind whose turn.end went missing. Both gap edges want exactly
    // this, so they share it rather than each keeping their own copy.
    const catchUpAfterGap = () => {
      const cb = workbenchEventsCallbacksRef.current;
      // A chat reading what this device saved recovers through the bootstrap
      // that could not answer: its window replaces everything shown, and a
      // transcript read of its own would race it for the transcript.
      if (offlineSessionIdRef.current === sessionIdRef.current) {
        void cb.refresh();
        return;
      }
      activityRecoverySeqRef.current += 1;
      void cb.reconcile({ force: true });
      void cb.refreshQueue();
      void cb.syncTurnState({ quiet: true });
      void cb.refreshSessionRow();
    };
    const disconnect = api.connectWorkbenchEvents({
      onMessageUpdated: (msg) => {
        if (msg.session_id !== sessionIdRef.current) return;
        // An action-state update is not another terminal event, unread message,
        // or reason to leave the reader's historical window.
        setMessages((current) => current.map((row) => row.id === msg.id ? msg : row));
      },
      // NB: match against sessionIdRef.current (the CURRENT route), NOT a
      // captured ``sessionId`` — this subscription stays alive across direct
      // session→session switches so switching chats never tears down SSE or
      // triggers a redundant reconnect/catch-up storm.
      onMessageNew: (msg) => {
        if (msg.session_id !== sessionIdRef.current) return;
        const cb = workbenchEventsCallbacksRef.current;
        // Activity lifecycle belongs to the Session, not its transcript viewport.
        // Apply it before history/cap filters can drop the message from this view;
        // detached completions only refresh storage, never reset the live group.
        if (showAgentActivityRef.current && shouldRefreshAgentActivityForMessage(msg)) {
          activityRecoverySeqRef.current += 1;
          if (isTerminalAgentMessage(msg)) cb.dispatchLive({ type: 'settle' });
          else if (isAgentActivityBoundaryMessage(msg)) cb.dispatchLive({ type: 'reset' });
          cb.scheduleActivityRefresh();
        }
        // Agent Activity rows (assistant / tool_call) only reach the browser when
        // the toggle streams them (message_mirror). Route them to the running
        // buffer — never the transcript. ``isTranscriptMessage`` already excludes
        // them, so the feature-off path is unchanged. A reverse Show Page mark is
        // no longer an ``assistant`` row — it arrives typed ``annotation`` — so it
        // cannot match here and needs no metadata-keyed exemption to escape the
        // activity buffer.
        if (showAgentActivityRef.current && isActivityMessageType(msg.type)) {
          activityRecoverySeqRef.current += 1;
          if (!historicalWindowRef.current) cb.ingestActivityRow(msg);
          if (hasUnconfirmedHostedInterruption(liveStateRef.current.rows)) cb.scheduleActivityRefresh();
          return;
        }
        if (!isTranscriptMessage(msg)) return;
        // A send this page gave back as a draft is recognised wherever the reader
        // is in the transcript, so the draft can be taken back.
        const streamedClientId = clientMessageIdOf(msg);
        const restoring = restorePassRef.current;
        if (streamedClientId && restoring?.sessionId === msg.session_id && restoring.sends.has(streamedClientId)) {
          restoring.streamed.add(streamedClientId);
          setRestoreRetry((n) => n + 1);
        }
        if (historicalWindowRef.current) return;
        // Reader scrolled up in an already-capped window: don't grow the DOM with a
        // live row they aren't looking at — detach the live tail so jump-to-latest
        // reloads it. Flip synchronously (not append-then-trim) so the SAME commit
        // gates mark-read: an unseen tail reply stays unread. The row is in SQLite
        // and returns on reload. Only reachable in 300+ row sessions.
        if (!followingTailRef.current && messagesRef.current.length >= MAX_RETAINED_MESSAGES) {
          setHistoricalWindow(true);
          return;
        }
        cb.appendMessage(msg);
        // Harness live rows can precede read-side provenance enrichment. Pull
        // the enriched REST row so trigger/source chips update without reload.
        if (needsHarnessProvenanceReconcile(msg)) void cb.reconcile();
        // Don't clear ``working`` from a result row here: with the queue, a
        // result can belong to an EARLIER turn while a newer queued turn is
        // already running, so clearing on it would hide Stop on the live turn
        // (Codex P2). ``turn.end`` is the authoritative end signal; a dropped
        // turn.end is recovered by syncTurnState (reconnect / visibility / the
        // while-working reconcile poll).
      },
      onTurnStart: (data) => {
        // markWorking (not setWorking): bump the epoch so a syncTurnState idle
        // reading already in flight can't clear this freshly-started turn.
        if (data.session_id === sessionIdRef.current) {
          const cb = workbenchEventsCallbacksRef.current;
          setRuntimeState((current) => ({ ...current, in_flight: true, foreground: 'running', model_recovery: [] }));
          // Agent Activity: a new turn begins → bump the generation (fresh empty
          // buffer). Any stale rows from the previous turn become invisible by
          // construction and can never merge with the new turn's rows.
          if (showAgentActivityRef.current) cb.dispatchLive({ type: 'turn_start' });
          cb.markWorking();
        }
      },
      onTurnEnd: (data) => {
        // The controller confirms the turn settled (terminal result, agent error,
        // or user cancel) — the authoritative end of the working state. There is
        // no turn-duration timeout, so this only fires on a REAL terminal signal.
        if (data.session_id === sessionIdRef.current) {
          const cb = workbenchEventsCallbacksRef.current;
          turnEpochRef.current += 1;
          activityForegroundRef.current = 'idle';
          setRuntimeState((current) => ({ ...current, in_flight: false, foreground: 'idle', model_recovery: [] }));
          workingSeededRef.current = false;
          turnKnownRef.current = true;
          workingRef.current = false;
          setWorking(false);
          // Agent Activity: the turn settled (result / error / interrupt) → mark the
          // generation settled and rebuild from storage. Authoritative idle makes a
          // trailing open group render as interrupted and clears the finished card's
          // buffer — the interrupt case needs no client-side snapshot or grace timer.
          if (showAgentActivityRef.current) {
            cb.dispatchLive({ type: 'settle' });
            cb.scheduleActivityRefresh();
          }
          // Turn start can materialize an inherited route even on an already-
          // bound legacy session. Reload the authoritative row on every settle
          // so the header picks up both that route and a first native bind.
          void cb.refreshSessionRow();
          void cb.syncTurnState();
          void cb.reconcile({ force: true });
        }
      },
      onQueueUpdated: (data) => {
        // The send-while-busy queue changed (enqueue / flush / per-item delete).
        if (data.session_id === sessionIdRef.current) void workbenchEventsCallbacksRef.current.refreshQueue();
      },
      onSessionActivity: (data) => {
        const cb = workbenchEventsCallbacksRef.current;
        if (data.session_id === sessionIdRef.current && data.event === 'model_recovery') {
          void cb.syncTurnState({ quiet: true });
          return;
        }
        if (data.session_id === sessionIdRef.current && data.event === 'archived') {
          // The session you're viewing was archived (here or in another tab) —
          // archive is terminal, so cancel any prepared external launch before
          // leaving the chat.
          showPageRequestRef.current += 1;
          setShowPageBusy(false);
          writeChatViewMode(data.session_id, 'chat');
          cb.goBack();
          return;
        }
        // A rename (from the sidebar or elsewhere) broadcasts the new title;
        // keep this chat's header in sync without a reload. Match the CURRENT
        // route via sessionIdRef like the handlers above.
        if (data.session_id !== sessionIdRef.current || data.event !== 'updated') return;
        if (!Object.prototype.hasOwnProperty.call(data, 'title')) return;
        const nextTitle = data.title ?? null;
        sessionRowRefreshGateRef.current.invalidate();
        cb.installServerSession((prev) => {
          if (!prev || prev.id !== data.session_id || prev.title === nextTitle) return prev;
          return { ...prev, title: nextTitle };
        });
        // The activity event carries only a partial Session projection. Its
        // title is newer than an in-flight full-row read, but it cannot replace
        // that read's native bind or materialized route, so retry after the
        // invalidation and converge on the complete committed row.
        void cb.refreshSessionRow();
      },
      // A socket that was down missed whatever happened while it was. This
      // covers every way a stream can break, including a mobile tab suspended
      // without a clean reconnect: ApiContext recycles a stream that cannot
      // prove it survived, so the recovery arrives here (Codex P2). A stream
      // that did prove it fires nothing — it already delivered them.
      onConnected: catchUpAfterGap,
      onAuthorizationChanged: (data) => {
        const currentSessionId = sessionIdRef.current;
        if (!currentSessionId) return;
        const cb = workbenchEventsCallbacksRef.current;
        // §3.2: /show admission follows the Instance Viewer role, so it is the
        // instance authorization revision (role ladder), not a per-resource ACL,
        // that can flip this session's page access. show_page no longer appears
        // in resource_kinds, so probe on the revision change instead.
        if (data.instance_authorization_revision != null) {
          void cb.probeShowPageAccess(currentSessionId);
        }
        setSessionCanChat(false);
        void api.getSession(currentSessionId, { cache: false })
          .then((nextSession) => {
            workbenchEventsCallbacksRef.current.installServerSession(nextSession);
            void workbenchEventsCallbacksRef.current.refresh();
          })
          .catch(() => workbenchEventsCallbacksRef.current.goBack());
      },
      onConnectionState: (state) => {
        const connected = state === 'connected';
        eventStreamConnectedRef.current = connected;
        setEventStreamConnected(connected);
        if (!connected) {
          activityRecoverySeqRef.current += 1;
          // Not from a hidden page in a shell with a direct path: this read
          // would take the page off that path (`nativeDirectPageHidden`). The
          // return catches up through `onConnected`, and the interval below
          // covers a stream that stays down; it never runs while hidden.
          if (!nativeDirectPageHidden()) void workbenchEventsCallbacksRef.current.syncTurnState({ quiet: true });
        }
      },
      onError: () => {
        // ApiContext owns the explicit retry loop; keep the page usable while
        // the turn-state fallback below reconciles durable activity data.
      },
    });
    return disconnect;
  }, [api, hasSessionId, workbenchEventsCallbacksRef]);

  useEffect(() => {
    setRuntimeState((current) => (
      current.pending_input_count === queue.length
        ? current
        : { ...current, pending_input_count: queue.length }
    ));
  }, [queue.length]);

  // Returning to visible after being hidden invalidates the idle-reconcile
  // dedup marker so the next reconciliation read re-verifies durable activity
  // without issuing an unsolicited fetch on a healthy idle tab with no timer.
  useEffect(() => {
    let wasHidden = document.visibilityState === 'hidden';
    const onVisibilityChange = () => {
      if (document.visibilityState === 'hidden') {
        wasHidden = true;
        return;
      }
      if (wasHidden && document.visibilityState === 'visible') {
        wasHidden = false;
        activityRecoverySeqRef.current += 1;
      }
    };
    document.addEventListener('visibilitychange', onVisibilityChange);
    return () => document.removeEventListener('visibilitychange', onVisibilityChange);
  }, []);

  // Reconcile (don't kill) while foreground or background work is present: there is no turn-duration
  // timeout, so a long agent can run for hours and must keep Stop + the indicator
  // the whole time. Instead of a force-clear timer, poll the controller's
  // authoritative ``GET /turn-state`` on an interval while ``working`` is true AND
  // the page is visible. ``syncTurnState``'s grace-guarded logic clears ``working``
  // only when the backend reports ``in_flight:false`` — so a dropped ``turn.end``
  // is recovered, while a still-running turn keeps Stop. Cleared when ``working``
  // flips false / on unmount; skipped while hidden (visibilitychange already
  // reconciles on resume).
  useEffect(() => {
    const hasBackgroundState =
      runtimeState.background_activities.length > 0 ||
      runtimeState.pending_activity_output_count > 0 ||
      runtimeState.connection === 'reconnecting';
    const needsStreamFallback = !eventStreamConnected;
    if (!working && !hasBackgroundState && !needsStreamFallback) return;
    const interval = window.setInterval(() => {
      if (document.visibilityState !== 'visible') return;
      void syncTurnState({ quiet: needsStreamFallback });
    }, hasBackgroundState || needsStreamFallback ? ACTIVITY_RECONCILE_INTERVAL_MS : WORKING_RECONCILE_INTERVAL_MS);
    return () => window.clearInterval(interval);
  }, [working, runtimeState.background_activities.length, runtimeState.pending_activity_output_count, runtimeState.connection, eventStreamConnected, syncTurnState]);

  const sendMessage = useCallback(
    async (
      text: string,
      attachments?: ComposerAttachment[],
      metadata?: Record<string, unknown>,
      references?: MentionReference[],
      { fromComposer = false }: { fromComposer?: boolean } = {},
    ) => {
      if (!writable) return false;
      // NB: no ``working`` guard — sending WHILE a turn runs is the queue
      // feature; the backend enqueues it (202) instead of refusing.
      const ready = (attachments ?? []).filter((a) => a.status === 'ready');
      if (!sessionId || (!text.trim() && ready.length === 0)) return;
      // Retire any pending Find or unread navigation at the shared send
      // boundary (covering composer submit, quick-reply clicks, and voice sends).
      cancelFindForSendRef.current?.();
      cancelPendingUnreadJump();
      const refs = references ?? [];
      const content =
        ready.length > 0 || refs.length > 0
          ? {
              text,
              ...(ready.length > 0
                ? {
                    attachments: ready.map((a) => ({
                      token: a.token,
                      name: a.name,
                      mime: a.mime,
                      size: a.size,
                      kind: a.kind,
                      url: a.url,
                      // Persist image pixel size when known so the box is reserved on
                      // reload (undefined keys drop out of the JSON).
                      width: a.width,
                      height: a.height,
                    })),
                  }
                : {}),
              // @-agent / #-session mention sidecar (see lib/mentions): the text
              // keeps the `@<name>` / `#<id>` markers; this carries resolved ids +
              // session titles for chip rendering and the backend reference block.
              ...(refs.length > 0 ? { references: refs } : {}),
            }
          : undefined;
      // The sent message is on screen at once, as the row it will be, and the
      // server's row takes its place when either the answer below or the stream
      // brings it (usePendingSends). Quick-reply clicks tag the row with the
      // agent message they answer, so the choice can be derived on reload.
      const clientId = newClientMessageId();
      const sentMetadata = { ...metadata, ...clientMessageMetadata(clientId) };
      const sentAt = new Date().toISOString();
      // The composer emptied in this same task: until the answer settles this send,
      // its words stay on the device, so a page torn down meanwhile can give them
      // back (lib/unacknowledgedSends).
      // A spoken message is kept by its voice take until it lands (lib/voiceTakeStore).
      const keepUntilAnswered = fromComposer && metadata?.input !== 'voice';
      if (keepUntilAnswered) {
        rememberSend({
          sessionId,
          clientId,
          text,
          attachments: ready.map((a) => ({
            token: a.token,
            name: a.name,
            mime: a.mime,
            size: a.size,
            kind: a.kind,
            url: a.url,
            ...(a.width !== undefined ? { width: a.width } : {}),
            ...(a.height !== undefined ? { height: a.height } : {}),
          })),
        });
      }
      // The row is drawn once, where the send goes (owner, 2026-11-12): it must
      // not appear in one place and then jump to the other.
      //  * A quick reply keeps its place under the question it answers.
      //  * In a Bot's conversation the user's message is P1: an idle Bot starts
      //    on it and a working one takes it into its Turn (steer), so it goes to
      //    the transcript either way (usePendingSends draws its steering row there).
      //  * Otherwise, sent while a turn is known to run, the server queues it
      //    (the controller starts a turn or queues the input, atomically), so it
      //    goes straight to the queue strip; known idle, to the transcript.
      //  * While the turn state is not known yet (a chat just opened: only the
      //    list's seed, or nothing), any guess can be wrong, so the row waits as
      //    a neutral sending line by the composer until the answer places it.
      // A turn ending in the same instant is the one remaining misprediction.
      const turnStateKnown = turnKnownRef.current && !workingSeededRef.current;
      const place: PendingSendPlace = metadata?.quick_reply_for || botConversation
        ? 'transcript'
        : !turnStateKnown
          ? 'undecided'
          : workingRef.current ? 'queue' : 'transcript';
      liveMessageIdsRef.current.add(clientId);
      addPendingSend({
        id: clientId,
        scope_id: null,
        session_id: sessionId,
        platform: 'avibe',
        author: 'user',
        type: 'user',
        source: 'user',
        author_id: readerPrincipal ?? null,
        author_name: null,
        native_message_id: null,
        parent_native_message_id: null,
        text,
        content: content ?? {},
        metadata: sentMetadata,
        created_at: sentAt,
        updated_at: sentAt,
        delivered_at: null,
        read_at: null,
      }, place);
      if (place === 'transcript') setSentRowFollow((n) => n + 1);
      // Sent from a historical search window: the message belongs under the live
      // tail, not grafted below old context, so the window starts moving there
      // now, while the POST is out.
      const moveToLatest = () => reloadLatestMessages().then((caughtUp) => {
        if (caughtUp && sessionId === sessionIdRef.current) setSentRowFollow((n) => n + 1);
        return caughtUp;
      });
      const latestWindow = place === 'transcript' && historicalWindowRef.current ? moveToLatest() : null;
      // Set when the pending row must outlive this call (a queued send).
      let settledLater = false;
      markWorking();
      setError(null);
      try {
        // Plain (non-streaming) POST: the turn runs fire-and-forget on the
        // controller and its reply arrives over the persistent ``message.new``
        // stream — we don't hold the response open. ``apiFetch`` attaches the
        // CSRF token that ``protect_mutating_ui_requests`` requires under
        // remote-access mode (raw ``fetch`` would 403).
        const requestBody = {
          text,
          ...(content ? { content } : {}),
          metadata: sentMetadata,
        };
        // This POST does not wait for the header's route writes, so a prompt sent
        // in the same breath as a model pick can be admitted on the route the row
        // still holds. The client cannot close that window: routing a turn and
        // sending it are separate requests (``POST /messages`` accepts text,
        // content and metadata only), so gating the send would trade the gap for
        // the very latency this optimistic path removes — a slow PATCH would make
        // Enter feel dead. Atomic admission belongs to the server.
        const response = await apiFetch(`/api/sessions/${encodeURIComponent(sessionId)}/messages`, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(requestBody),
        });
        const body = await response.json().catch(() => null);
        if (isSessionArchivedConflict(response.status, body)) {
          // Archive is terminal. Clear the original session's draft even when
          // this response settles after navigation, and do not return false:
          // false tells Composer to restore a retryable submission.
          cancelPendingDraftSave(sessionId);
          api.convergeSessionArchived(sessionId);
          if (sessionId === sessionIdRef.current) {
            setWorking(false);
            setError(t('chat.archived.sendBlocked'));
          }
          return;
        }
        if (!response.ok) {
          // A reserved ordinary message may already have cleared the server
          // draft. Start recovery for its original session before any page
          // staleness decision; the old Composer will then persist its restore
          // even if navigation unmounted it. Quick replies never advance drafts.
          if (!metadata?.quick_reply_for && body?.draft_advanced !== false) {
            void api.recoverSessionDraftAfterRejectedSend(sessionId);
          }
          if (sessionId === sessionIdRef.current) {
            void syncTurnStateRef.current?.();
            setWorking(false);
            // Routes answer either a server-localized ``_coded_error_response``
            // (``{"error": {code, message}, code, message}``) or the flat
            // ``{"error": "<sentence>"}`` shape — ``String(body.error)`` would
            // render the nested object as literal "[object Object]".
            const localized = parseServerLocalizedRejection(body);
            if (localized) {
              setError(localized.message);
            } else {
              const parsed = body ? selectApiErrorFields(body, `HTTP ${response.status}`) : null;
              setError(
                parsed
                  ? parsed.code
                    ? t(`errors.${parsed.code}`, { defaultValue: parsed.fallback })
                    : parsed.fallback
                  : body?.detail
                    ? String(body.detail)
                    : `HTTP ${response.status}`,
              );
            }
          }
          return false;
        }
        // Reserving an accepted message advances the server draft to a blank
        // revision. Apply that exact causal revision before handling this chat's
        // UI response, so text typed while the POST was in flight is rebased and
        // synced even if the user has already navigated to another session.
        if (
          response.ok
          && body?.draft_advanced === true
          && body?.draft
          && typeof body.draft === 'object'
        ) {
          // Cancel any debounced autosave still queued for this session before
          // reconciling: an unchanged blank draft has already converged on the
          // server, and any text typed while the POST was in flight is rebased
          // and persisted immediately by reconcileSessionDraftAfterSend.
          cancelPendingDraftSave(sessionId);
          void api.reconcileSessionDraftAfterSend(sessionId, body.draft);
        }
        // If the user switched chats while this POST was in flight, the response
        // belongs to the previous session — don't append it / mutate working /
        // error on the chat they moved to (Codex P2). The turn still ran for the
        // original session; its rows live there.
        if (sessionId !== sessionIdRef.current) return;
        if (body?.already_answered) {
          // A duplicate quick-reply the backend already had (stale tab / missed
          // event): no turn started HERE. Reconcile authoritatively rather than
          // force-clearing — a genuinely-running turn (e.g. clicking an old group
          // while a turn runs) must keep its Stop/thinking state. Return false so
          // the quick-reply group drops its optimistic lock instead of staying
          // stuck highlighting the rejected choice.
          syncTurnStateRef.current?.();
          return false;
        }
        if (body?.queued) {
          // Sent while a turn was running → enqueued: the message moves to the
          // queue above the composer (also announced by queue.updated). A turn IS
          // in flight, so keep working/Stop. The pending row stays until the
          // message shows in the queue strip, or in the transcript if a turn took
          // it first (queuedSendsRef); a failed read keeps it for the next one
          // (queue.updated, a reconnect), so the message is never in neither
          // place. The composer is free again at once.
          settledLater = true;
          // An undecided row now knows its place. A Bot steer (P1, still being taken
          // into the Turn) stays in the transcript; only a genuinely queued or held
          // message goes to the strip.
          movePendingSend(
            clientId,
            botConversation && STEERING_STATES.has(String(body.state ?? '')) ? 'transcript' : 'queue',
          );
          queuedSendsRef.current.set(clientId, {
            sessionId,
            deliveryId: String(body.id ?? ''),
            afterQueueRead: queueReadGenerationRef.current,
            afterTranscriptRead: null,
          });
          void refreshQueue();
          return;
        }
        // A turn started: the server's row replaces the pending one. From a
        // historical window (also one the stream detached meanwhile), it lands
        // once the live tail is in place; a failed reload leaves it below the
        // window, as before.
        if (body?.id) {
          const message = body as WorkbenchMessage;
          await (latestWindow ?? (historicalWindowRef.current ? moveToLatest() : null));
          if (sessionId !== sessionIdRef.current) return;
          appendMessage(message);
          // Not drawn in the transcript (undecided, or a queue guess a turn ending
          // beat): it appears there in this render, and the transcript follows it.
          if (place !== 'transcript') setSentRowFollow((n) => n + 1);
        }
      } catch (err) {
        if (!metadata?.quick_reply_for) {
          void api.recoverSessionDraftAfterRejectedSend(sessionId);
        }
        if (sessionId === sessionIdRef.current) {
          // The request may have raced a turn owned by another tab or source.
          // Reconcile rather than clearing that turn's Stop state optimistically.
          void syncTurnStateRef.current?.();
          setWorking(false);
          setError(errorMessage(err) ?? String(err));
        }
        // Recovery belongs to the original session, while UI mutation is gated
        // above. Returning false also lets an unmounted old Composer persist its
        // submitted text after navigation.
        return false;
      } finally {
        // Every outcome ends the pending row, in the same render as the row that
        // replaces it (or the error and restored draft that withdraw it).
        if (!settledLater) settlePendingSend(clientId);
        // Answered either way: the instance holds it, or the composer gets it back.
        if (keepUntilAnswered) settleSend(sessionId, clientId);
      }
    },
    [
      sessionId,
      api,
      cancelPendingDraftSave,
      cancelPendingUnreadJump,
      appendMessage,
      addPendingSend,
      movePendingSend,
      settlePendingSend,
      botConversation,
      readerPrincipal,
      refreshQueue,
      markWorking,
      reloadLatestMessages,
      t,
      writable,
    ],
  );

  // @ mention source (docs/plans/bots.md D3): the Owner's Bots first, then every
  // enabled Agent, filtered client-side (both sets are small and already loaded).
  // An Agent that is a Bot appears once, as the Bot.
  const searchAgents = useCallback(
    async (query: string): Promise<MentionSearchResult[]> => {
      const q = query.trim().toLowerCase();
      // The live Bot list decides which Agents are Bots: this page's Agent rows are
      // a bootstrap snapshot, and a Bot removed since then is an Agent again.
      const botAgents = liveBotAgentNames({ bots, listed: botsListed, canManage: canManageBots });
      const botResults: MentionSearchResult[] = bots
        .filter((bot) => !q || botDisplayName(bot).toLowerCase().includes(q) || bot.handle.includes(q))
        .map((bot) => ({ kind: 'bot', handle: bot.handle, display_name: botDisplayName(bot), avatar: bot.avatar }));
      const agentResults: MentionSearchResult[] = agents
        .filter((a) => isSelectableAgent(a, botAgents))
        // Names with the marker terminator (`>`) or a newline can't round-trip
        // through @<agent:name>, so they aren't mentionable.
        .filter((a) => !/[>\n]/.test(a.name))
        .filter((a) => !q || a.name.toLowerCase().includes(q))
        .map((a) => ({ kind: 'agent', name: a.name, agent_id: a.id, backend: a.backend, description: a.description }));
      return [...botResults, ...agentResults];
    },
    [agents, bots, botsListed, canManageBots, botDisplayName],
  );

  // # reference source: recent active sessions machine-wide (excluding the current
  // one); ≥2 chars switches to a global title search via the server-side ``q``.
  const searchSessions = useCallback(
    async (query: string) => {
      const q = query.trim();
      const broad = q.length >= 2;
      const res = await api.listSessions(
        broad
          ? { q, status: 'active', limit: 24, cache: false }
          : { status: 'active', limit: 12, cache: true },
      );
      return res.sessions
        .filter((s) => s.id !== sessionId)
        .slice(0, broad ? 20 : 8)
        .map((s) => ({ session_id: s.id, title: s.title }));
    },
    [api, sessionId],
  );

  // One action path serves inline view changes and external launches. Every
  // target first ensures the page and sends the same first-build prompt; only
  // the inline target changes this chat's remembered surface.
  const performShowPageAction = useCallback(
    async (sid: string, target: 'inline' | 'prepare'): Promise<boolean> => {
      if (!canOpenShowPage || readOnly) return false;
      // Read-only readers (Viewers, or callers without session-level edit
      // access) cannot call `/ensure`, which requires both instance and
      // project edit authority. When `/access` confirmed an existing page they
      // may view, open the authenticated `/show/<sid>/` surface directly.
      if (!canCreateShowPage) {
        if (target === 'inline') {
          setShowPageUrl(showPageEmbeddedPath(showPagePrivatePath(sid)));
          setShowPageMode(true);
          writeChatViewMode(sid, 'show-page');
        }
        return true;
      }
      const request = ++showPageRequestRef.current;
      setShowPageBusy(true);
      try {
        const res = await api.ensureShowPage(sid);
        // Bail if the user switched chats or explicitly selected Chat while ensure
        // was in flight. The request id closes the same-session ?view=chat race.
        if (sessionIdRef.current !== sid || showPageRequestRef.current !== request) return false;
        if (res?.ok) {
          if (target === 'inline') {
            // Public pages are served under /p/<share_id>/; private under /show/<id>/.
            setShowPageUrl(
              showPageEmbeddedPath(
                res.visibility === 'public' && res.share_id
                  ? `/p/${encodeURIComponent(res.share_id)}/`
                  : `/show/${encodeURIComponent(sid)}/`,
              ),
            );
            setShowPageMode(true);
            writeChatViewMode(sid, 'show-page');
          }
          // First open (or a prior prompt that failed to send) asks the agent to
          // build the visualization. sendMessage returns false on a failed send;
          // track it so the NEXT toggle retries — the page row exists after this,
          // so `existed` alone would never re-prompt a created-but-unprompted page.
          // Never on a read-only (archived) session: the store refuses to CREATE a
          // page there, but a session archived after a failed prompt is still in the
          // retry set, and re-prompting it would only 409. The header no longer
          // offers the toggle at all once the session reads archived, so this is the
          // callback-level backstop for an invocation that raced that render.
          if (!readOnly && (res.existed === false || showPagePromptRetryRef.current.has(sid))) {
            void sendMessage(t('chat.showPage.prompt')).then((sent) => {
              if (sent === false) showPagePromptRetryRef.current.add(sid);
              else showPagePromptRetryRef.current.delete(sid);
            });
          }
          return true;
        }
        return false;
      } catch {
        // apiFetch already surfaced a toast; stay in chat view.
        return false;
      } finally {
        if (sessionIdRef.current === sid && showPageRequestRef.current === request) {
          setShowPageBusy(false);
        }
      }
    },
    [canCreateShowPage, canOpenShowPage, readOnly, api, sendMessage, t],
  );

  const openShowPage = useCallback(
    (sid: string) => performShowPageAction(sid, 'inline'),
    [performShowPageAction],
  );

  const prepareShowPageLaunch = useCallback(
    (sid: string) => performShowPageAction(sid, 'prepare'),
    [performShowPageAction],
  );

  const toggleShowPage = useCallback(async () => {
    const sid = sessionId;
    if (!sid) return;
    if (showPageMode) {
      selectChatView(sid, true);
      return;
    }
    await openShowPage(sid);
  }, [openShowPage, selectChatView, sessionId, showPageMode]);

  // Restore a session's last selected surface after its authoritative row loads.
  // Explicit chat/message deep links win, and archived sessions permanently fall
  // back to Chat because their Show Page is offline.
  useEffect(() => {
    const sid = sessionId;
    if (!sid || session?.id !== sid || showPageRestoreAttemptRef.current === sid) return;
    if (readOnly) {
      showPageRestoreAttemptRef.current = sid;
      writeChatViewMode(sid, 'chat');
      setShowPageViewResolved(true);
      return;
    }
    if (showChatSignal || deepLinkMessageId || openedFromNotification || readChatViewMode(sid) !== 'show-page') {
      showPageRestoreAttemptRef.current = sid;
      setShowPageViewResolved(true);
      return;
    }
    if (showPageRestoreAccess === 'wait') return;
    showPageRestoreAttemptRef.current = sid;
    if (showPageRestoreAccess === 'deny') {
      writeChatViewMode(sid, 'chat');
      setShowPageViewResolved(true);
      return;
    }
    void openShowPage(sid).finally(() => {
      if (sessionIdRef.current === sid && showPageRestoreAttemptRef.current === sid) {
        setShowPageViewResolved(true);
      }
    });
  }, [deepLinkMessageId, openShowPage, openedFromNotification, readOnly, session?.id, sessionId, showChatSignal, showPageRestoreAccess]);

  // Keep the author preview on the authenticated route. The guest-facing /p
  // route has separate admission rules and intentionally rejects Limited pages
  // until signed-in guest admission is available.
  const handleShowPagePayload = useCallback((next: ShowPageLinkInfo) => {
    const path = editorPath(next);
    if (path) setShowPageUrl(showPageEmbeddedPath(path));
  }, []);

  // A quick-reply click sends the chosen label as a normal user turn, tagged with
  // the agent message it answers so the group can lock + highlight the choice on
  // reload (the answered state is derived from this metadata).
  const handleQuickReply = useCallback(
    // Send the chosen label as a normal user turn, tagged with the agent message
    // it answers. The backend records the choice on THAT agent message (the
    // message text is the label), so the lock derives from one authoritative
    // field. Returns sendMessage's result so the group can unlock on a failed send.
    (messageId: string, choice: string) => sendMessage(choice, undefined, { quick_reply_for: messageId }),
    [sendMessage],
  );

  const handleFailureRetry = useCallback(async (messageId: string, options?: FailureRetryOptions): Promise<boolean> => {
    const sid = sessionId;
    if (!sid || !writable) return false;
    setError(null);
    try {
      // A notice-bound action does not read, clear, or restore the composer.
      // ``continueOnBackend`` moves the session to that backend's built-in Agent
      // first, in the same server transaction as the retry.
      const { response, body: replied } = await requestFailureRetry(sid, messageId, options);
      const body = replied as (Partial<WorkbenchMessage> & {
        retry_notice?: WorkbenchMessage; state?: string; queued?: boolean; delivery_state?: string;
      }) | null;
      if (sid !== sessionIdRef.current) return false;
      if (body?.retry_notice) {
        const notice = body.retry_notice as WorkbenchMessage;
        setMessages((current) => current.map((row) => row.id === notice.id ? notice : row));
      }
      if (isSessionArchivedConflict(response.status, body)) {
        api.convergeSessionArchived(sid);
      }
      if (!response.ok) {
        const localized = parseServerLocalizedRejection(body);
        if (localized) {
          setError(localized.message);
        } else {
          const parsed = body ? selectApiErrorFields(body, t('chat.retryFailed')) : null;
          setError(parsed?.code
            ? t(`errors.${parsed.code}`, { defaultValue: parsed.fallback })
            : parsed?.fallback ?? t('chat.retryFailed'));
        }
        return false;
      }
      // The retry's input row joins the transcript like any other ingest, through
      // the same type filter: Vibey's retry is a hidden control row (it resumes the
      // transcript and writes no input), which no transcript read ever returns.
      if (
        body?.author && body?.id && body?.state !== 'reserved' && !body?.queued
        && isTranscriptMessage(body as WorkbenchMessage)
      ) {
        if (historicalWindowRef.current) await reloadLatestMessages();
        else appendMessage(body as WorkbenchMessage);
      }
      void refreshQueue();
      // The header shows the Agent the session moved to.
      if (options?.continueOnBackend) void refreshSessionRow();
      return retryAdmitted(body);
    } catch (err) {
      if (sid === sessionIdRef.current) setError(errorMessage(err) ?? t('chat.retryFailed'));
      return false;
    } finally {
      if (sid === sessionIdRef.current) void syncTurnStateRef.current?.();
    }
  }, [sessionId, writable, api, appendMessage, reloadLatestMessages, refreshQueue, refreshSessionRow, t]);

  const stopMessage = useCallback(async () => {
    if (!sessionId || !working) return;
    try {
      const res = await api.cancelSession(sessionId);
      // Drop a stale response after a chat switch — it must not clear B's
      // working or stamp A's error on B (Codex P2).
      if (sessionId !== sessionIdRef.current) return;
      // On success the backend is interrupted and the authoritative ``turn.end``
      // clears the working state, so we don't clear it here.
      if (res && res.status === 'stale_released') {
        activityRecoverySeqRef.current += 1;
        setWorking(false);
        void syncTurnState();
      } else if (res && res.ok === false) {
        if (res.code === 'not_in_flight') {
          // The controller has no running turn — our working state was stale
          // (a missed turn.end). Clear it instead of leaving Stop stuck (Codex P2).
          activityRecoverySeqRef.current += 1;
          setWorking(false);
          void syncTurnState();
        } else {
          // The stop didn't reach the backend (e.g. 503); the turn may still be
          // live, so keep Stop available + surface the failure.
          setError(res.detail ? String(res.detail) : t('chat.stopFailed'));
        }
      }
    } catch (err) {
      // The cancel request itself threw (network) — surface it; keep Stop.
      if (sessionId === sessionIdRef.current) setError(errorMessage(err) ?? String(err));
    }
  }, [api, sessionId, working, t, syncTurnState]);

  const removeQueued = useCallback(
    async (messageId: string) => {
      if (!sessionId) return;
      setQueue((prev) => prev.filter((m) => m.id !== messageId)); // optimistic
      try {
        await api.removeQueuedMessage(sessionId, messageId);
      } catch {
        void refreshQueue(); // restore on failure
      }
    },
    [api, sessionId, refreshQueue],
  );

  // Pull a queued message back into the composer (to edit / resend) and drop it
  // from the queue. Delete server-side FIRST and only append the text once the
  // row is actually gone — otherwise a failed delete would leave the message
  // both queued (still scheduled to send) and editable in the composer, i.e. a
  // duplicate turn. Append (not replace) so an existing draft isn't clobbered.
  const recallQueued = useCallback(
    async (item: WorkbenchMessage) => {
      const sid = sessionId;
      if (!sid) return;
      try {
        const { removed } = await api.removeQueuedMessage(sid, item.id);
        // Bail if the user switched sessions during the request — otherwise we'd
        // stage the old row's text into a different session's composer.
        if (sessionIdRef.current !== sid) return;
        // ``removed: false`` means the row was already gone (double-click, or a
        // concurrent flush/other tab). Don't stage the text — that would requeue
        // a duplicate — just resync the queue.
        if (!removed) {
          void refreshQueue();
          return;
        }
        setQueue((prev) => prev.filter((m) => m.id !== item.id));
        if (item.text) composerRef.current?.appendText(item.text);
      } catch {
        if (sessionIdRef.current === sid) void refreshQueue();
      }
    },
    [api, sessionId, refreshQueue],
  );

  const sendQueueNow = useCallback(async () => {
    // Promote the exact FIFO head: steer the current turn without interrupting
    // it, or start a new turn if idle. Only a compatible prefix may be claimed.
    const sid = sessionId;
    if (!sid || queue.length === 0 || sendingQueueNow || isQueueDeliveryFenced(queue[0])) return;
    // Sending ends the typing on a phone: the soft keyboard closes, as after Send.
    dismissSoftKeyboard();
    const requestGeneration = ++queueSendGenerationRef.current;
    const isCurrentRequest = () =>
      requestGeneration === queueSendGenerationRef.current && sid === sessionIdRef.current;
    // Give the click an immediate visual response during admission.
    // The queue stays visible until admission succeeds so a
    // failed or ambiguous request never hides work the user may need to retry.
    setSendingQueueNow(true);
    setError(null);
    const messageId = queue[0].id;
    // Reflect admission immediately, but only undo this optimistic working
    // state if no newer authoritative Turn event has arrived in the meantime.
    markWorking();
    const turnEpochAtSend = turnEpochRef.current;
    const reconcileFailure = async (keepWorking = false, explicitMessage?: string | null) => {
      const refreshedQueue = await refreshQueue(isCurrentRequest);
      if (!isCurrentRequest()) return;
      if (!keepWorking && turnEpochAtSend === turnEpochRef.current) setWorking(false);
      if (explicitMessage) {
        setError(explicitMessage);
        return;
      }
      // HTTP refusals and transport failures have the same evidence boundary:
      // retry advice is safe only for this exact, still-unfenced Delivery.
      // A gone/fenced row or an unreadable/superseded snapshot is ambiguous.
      const retryable = refreshedQueue?.some(
        (item) => item.id === messageId && !isQueueDeliveryFenced(item),
      ) ?? false;
      const unknownBot = retryable ? undefined : botForSession(sid);
      setError(retryable
        ? t('chat.queue.sendFailed')
        : unknownBot
          ? t('bots.conversation.sendStatusUnknown', { name: botDisplayName(unknownBot) })
          : t('chat.queue.sendStatusUnknown'));
    };
    try {
      const res = await api.sendQueuedNow(sid, messageId);
      // Drop every effect from a request that lost ownership while it was in
      // flight, including responses that arrive after a newer send starts.
      if (!isCurrentRequest()) return;
      if (res && res.ok === false) {
        // stop_failed: the controller left the ORIGINAL turn running and the
        // queue intact — preserve the existing Stop visibility behavior.
        // Response detail is a transport/controller diagnostic, not
        // user-facing copy. Reconcile even HTTP failures such as stale_head:
        // another tab may already have sent the clicked Delivery.
        const localized = parseServerLocalizedRejection(res);
        await reconcileFailure(res.code === 'stop_failed', localized?.message);
        return;
      } else if (res?.status === 'queued') {
        const deferredBot = botForSession(sid);
        setError(res.reason === 'attachments_unavailable'
          ? t(deferredBot ? 'bots.conversation.attachmentsUnavailable' : 'chat.queue.attachmentsUnavailable')
          : deferredBot
            ? t('bots.conversation.sendDeferred', { name: botDisplayName(deferredBot) })
            : t('chat.queue.sendDeferred'));
      } else if (res?.status === 'empty') {
        // Nothing was actually flushed (a stale queue item already gone) — no
        // turn is starting, so drop the optimistic working state + resync.
        if (turnEpochAtSend === turnEpochRef.current) setWorking(false);
      } else {
        // A successful admission may only claim the compatible prefix.
        // Re-read the authoritative queue instead of assuming the whole visible
        // batch was flushed.
      }
      await refreshQueue(isCurrentRequest);
    } catch {
      // The same ownership guard applies to failures: an older request must not
      // clear the new chat's working state or surface a stale error.
      if (isCurrentRequest()) {
        await reconcileFailure();
      }
    } finally {
      if (isCurrentRequest()) {
        setSendingQueueNow(false);
      }
    }
  }, [api, sessionId, queue, sendingQueueNow, t, refreshQueue, markWorking, botForSession, botDisplayName]);

  useEffect(() => {
    refresh();
  }, [refresh]);

  // Highlight a message for ~3s then fade it out (the actual fade is the CSS
  // ``msg-highlight`` keyframe on the row; this just owns the on/off window).
  // The timer is tracked in a ref so a second jump (or unmount) clears the
  // previous one instead of leaving a stale highlight or a dangling timeout.
  const startHighlight = useCallback((id: string) => {
    if (highlightTimerRef.current !== null) window.clearTimeout(highlightTimerRef.current);
    setHighlightedId(id);
    highlightTimerRef.current = window.setTimeout(() => {
      highlightTimerRef.current = null;
      setHighlightedId(null);
    }, 3000);
  }, []);

  // Deep-link jump: when ?msg=<id> is present and the target session's data has
  // loaded, scroll to + highlight that message. If it's already in the loaded
  // transcript we jump straight there; otherwise we fetch the centered window
  // and replace the transcript with it as read-only context. The user can page
  // older from that window; returning to live tail is an explicit reload via the
  // jump-to-latest button. Guarded by handledJumpRef so it runs exactly once per
  // ``msg`` value, and gated on the session being present + matching the current
  // route (so a stale load can't jump the new chat). The param is cleared at the
  // end either way so a re-render / visibility gap-recovery never re-fires the
  // jump.
  useEffect(() => {
    const targetMsg = deepLinkMessageId;
    if (!targetMsg || !sessionId) return;
    if (handledJumpRef.current === targetMsg) return;
    // Wait until THIS session's initial data is present (refresh resolved and
    // the loaded session matches the route) — before that the loaded-vs-around
    // decision and the scroll target wouldn't be meaningful.
    if (loading || session?.id !== sessionId) return;
    handledJumpRef.current = targetMsg;
    const requestSessionId = sessionId;

    // If the user is viewing this same session in Show Page mode, the chat
    // surface (transcript) is hidden behind the iframe — a scroll + highlight
    // there would be unseen. Exit Show Page mode so the chat is visible for the
    // jump (the user came here from a search result, so they want the message).
    showPageRestoreAttemptRef.current = sessionId;
    selectChatView(sessionId, true);

    // Clear only ``msg`` (preserve any other query params) so a re-render /
    // visibility gap-recovery can't re-fire the jump. Read the live URL so we
    // don't need the reactive ``searchParams`` in this effect's deps.
    const clearParam = () => {
      const next = new URLSearchParams(window.location.search);
      next.delete('msg');
      setSearchParams(next, { replace: true });
    };

    // Deep-link jump takes ownership of the transcript: retire any pending Find or unread navigation.
    cancelFindForSendRef.current?.();
    cancelPendingUnreadJump();

    // A notification tap (?from=notification) always lands on the latest
    // message and stays pinned to the tail, even when newer rows arrived after
    // the notified message. Centering on a specific message is reserved for
    // explicit message links (in-app Search, mentions, shared links).
    if (openedFromNotification) {
      if (historicalWindowRef.current) {
        void reloadLatestMessages().then((installed) => {
          if (installed && requestSessionId === sessionIdRef.current) {
            setSentRowFollow((n) => n + 1);
          }
        });
      } else {
        setSentRowFollow((n) => n + 1);
      }
      clearParam();
      return;
    }

    // Already loaded → jump directly, no fetch. Read the CURRENT transcript via
    // the ref so this effect doesn't depend on ``messages`` (an SSE/reconcile
    // update would otherwise re-run it, and its cleanup would cancel the
    // in-flight around-fetch — dropping the fetched window so ``msg`` never
    // scrolls/clears) (Codex P2).
    if (messagesRef.current.some((m) => m.id === targetMsg)) {
      setJumpTarget(targetMsg);
      startHighlight(targetMsg);
      clearParam();
      return;
    }

    // Not loaded → fetch the centered window and swap the transcript to it. A
    // window this device holds around the target shows first, and the server's
    // replaces it (docs/plans/local-sync-store.md section 4.3).
    let cancelled = false;
    let answered = false;
    // A bootstrap that lands while the store answers (the reconnect after an
    // offline open) restarts this effect through ``loading``, which cancels it.
    const painted = isChatSnapshotPainted();
    const savedWindow = readLocalStoreAround(requestSessionId, targetMsg).then((local) => {
      if (!local || cancelled || answered || requestSessionId !== sessionIdRef.current) return;
      const window = local.messages.filter(isTranscriptMessage);
      if (!window.some((row) => row.id === targetMsg)) return;
      deepLinkWindowShownRef.current = targetMsg;
      // While painted, they leave when its bootstrap lands.
      if (painted) for (const row of window) savedRowsRef.current.add(row);
      setMessages(window);
      deepLinkWindowHandledRef.current = !local.reachesTail;
      setOlderCursor(local.startReached ? null : window[0].id);
      setHistoricalWindow(!local.reachesTail);
      setJumpTarget(targetMsg);
      startHighlight(targetMsg);
    });
    void (async () => {
      try {
        const res = await api.listSessionMessages(requestSessionId, { aroundId: targetMsg, cache: false });
        if (cancelled || requestSessionId !== sessionIdRef.current) return;
        answered = true;
        const window = res.messages.filter(isTranscriptMessage);
        if (window.length === 0) {
          // Unknown / deleted / cross-session id — leave the normal tail load
          // intact (don't replace messages or highlight); just drop the param.
          // A saved window shown around it is stale: the live tail replaces it.
          if (deepLinkWindowShownRef.current === targetMsg) void reloadLatestMessages();
          clearParam();
          return;
        }
        // Replace the transcript with the centered window. Keep the older cursor
        // for reading above the match. If there are newer rows beyond this
        // window, treat it as historical context and require the down-arrow to
        // reload the live tail; if not, it already reaches the tail and can keep
        // normal pinned/follow behavior. Rows a saved window showed keep their
        // id, so the target stays where the reader sees it.
        if (painted) for (const row of window) savedRowsRef.current.add(row);
        setMessages(window);
        const reachesHistoricalWindow = Boolean(res.next_after_id);
        deepLinkWindowHandledRef.current = reachesHistoricalWindow;
        setOlderCursor(res.next_before_id ?? null);
        setHistoricalWindow(reachesHistoricalWindow);
        setJumpTarget(targetMsg);
        startHighlight(targetMsg);
        clearParam();
      } catch (error) {
        // Fetch failed — keep whatever the normal load produced, drop the param
        // so a re-render doesn't loop, and let the user retry from search. When
        // the server could not be reached, the saved window is all there is: let
        // its read finish first (dropping the param ends this effect's reads).
        if (serverUnreachable(error)) await savedWindow.catch(() => undefined);
        // A refusal is the server's say: a saved window shown ahead of it goes.
        else if (deepLinkWindowShownRef.current === targetMsg) void reloadLatestMessages();
        if (!cancelled && requestSessionId === sessionIdRef.current) clearParam();
      }
    })();
    return () => {
      // ``cancelled`` trips only on session-change / unmount / a new ``msg``
      // target — NOT on a ``messages`` change (it isn't a dep), so an SSE or
      // reconcile update can't cancel the in-flight around-fetch (Codex P2).
      cancelled = true;
    };
    // Depend on ``session?.id`` (stable), NOT the whole ``session`` object: a
    // title / native-bind / agent_status update landing while the around-fetch
    // is in flight would otherwise re-run this effect — running the cleanup
    // (cancelling the fetch), then exiting via handledJumpRef so the fetched
    // window is dropped and ``?msg`` stays unhandled (Codex P2). The closure
    // still reads ``session`` for the ``!session`` / ``session.id !== sessionId``
    // readiness checks; it only needs to re-run when the id changes.
  }, [api, cancelPendingUnreadJump, deepLinkMessageId, loading, openedFromNotification, selectChatView, session?.id, sessionId, setSearchParams, startHighlight, isChatSnapshotPainted, reloadLatestMessages]);

  // Re-arm the jump guard once ``?msg=`` is gone. ``clearParam`` (above) nulls
  // the param after handling, so without this re-selecting the SAME search hit
  // (which re-adds the same ``?msg=``) would be treated as already-handled and
  // the jump effect would exit without scrolling/highlighting. The jump effect
  // sets ``handledJumpRef`` BEFORE clearing the param, so this reset only
  // re-enables the NEXT navigation to that id — it can't double-fire the
  // current jump.
  useEffect(() => {
    if (!deepLinkMessageId) handledJumpRef.current = null;
  }, [deepLinkMessageId]);

  // Clear a pending highlight timer on unmount so it can't fire after teardown.
  useEffect(() => {
    return () => {
      if (highlightTimerRef.current !== null) {
        window.clearTimeout(highlightTimerRef.current);
        highlightTimerRef.current = null;
      }
    };
  }, []);

  // The user is actively viewing this session's live transcript, so an agent reply is seen,
  // not "new". Clear unread whenever it appears — on open, or when a realtime
  // inbox.session.updated lands after a reply — so the Inbox/sidebar never badge
  // the chat you're looking at. Reactive to the unread map, so it's race-free
  // against the cross-process event ordering. Owning this on the mounted route
  // also keeps a canceled blocked navigation from clearing unread state early.
  //
  // The Inbox clears the count before the write and puts it back when the write
  // is refused, which this effect sees as unread again. So a refusal is
  // remembered for that count: the next try waits for a new count, another
  // session, or the view closing and opening again, instead of re-sending at
  // once forever (an offline fetch fails without a round trip). Any read seen
  // since (another tab, "Mark all read", a later write of this effect) ends the
  // unread state the refusal was about, so it is forgotten: a later reply that
  // happens to bring the same count back is new. The refusal is recorded after
  // the Inbox has put the count back, so its own clear is never seen after it.
  const refusedReadRef = useRef<{ sessionId: string; count: number } | null>(null);
  const currentSessionInboxUnread = sessionId ? unreadBySession[sessionId] ?? 0 : 0;
  useEffect(() => {
    // Org members without chat capability are viewers; viewing must not
    // consume the owner's unread state.
    if (!canChat) return;
    if (!canMarkConversationRead({
      pageActive: pagePresented,
      routeSurfaceActive,
      sessionReady: !loading && session?.id === sessionId && hydratedTranscriptSessionId === sessionId,
      viewResolved: showPageViewResolved,
      historicalWindow,
      showPageActive,
      foregroundAppWindow: isDesktop && foregroundAppWindowId !== null,
    })) {
      refusedReadRef.current = null;
      return;
    }
    const count = Math.max(currentSessionInboxUnread, bootstrapUnreadPendingClear);
    if (!sessionId || count <= 0) {
      refusedReadRef.current = null;
      return;
    }
    const refused = refusedReadRef.current;
    if (refused?.sessionId === sessionId && refused.count === count) return;
    void markInboxRead(sessionId).then((applied) => {
      if (!applied) refusedReadRef.current = { sessionId, count };
      else {
        if (refusedReadRef.current?.sessionId === sessionId) refusedReadRef.current = null;
        setBootstrapUnreadPendingClear(0);
      }
    });
  }, [
    sessionId,
    currentSessionInboxUnread,
    bootstrapUnreadPendingClear,
    markInboxRead,
    loading,
    session?.id,
    hydratedTranscriptSessionId,
    showPageViewResolved,
    historicalWindow,
    pagePresented,
    routeSurfaceActive,
    showPageActive,
    isDesktop,
    foregroundAppWindowId,
    canChat,
  ]);

  const handleJumpToUnread = useCallback(() => {
    const targetId = visitUnread && visitUnread.sessionId === sessionId
      ? visitUnread.firstUnreadMessageId
      : null;
    if (!sessionId || !targetId) return;
    const reqSessionId = sessionId;
    const gen = ++unreadJumpGenerationRef.current;
    if (messagesRef.current.some((m) => m.id === targetId)) {
      setUnreadJumpTarget(targetId);
      return;
    }
    setUnreadJumpLoading(true);
    const claimSnapshot = beginTranscriptSnapshotRead(reqSessionId);
    void (async () => {
      try {
        const res = await api.listSessionMessages(reqSessionId, { aroundId: targetId, cache: false });
        if (reqSessionId !== sessionIdRef.current || gen !== unreadJumpGenerationRef.current) return;
        const windowRows = res.messages.filter(isTranscriptMessage);
        if (windowRows.length === 0) return;
        if (claimSnapshot()) {
          setMessages(windowRows);
          const reachesHistoricalWindow = Boolean(res.next_after_id);
          setOlderCursor(res.next_before_id ?? null);
          setHistoricalWindow(reachesHistoricalWindow);
          setUnreadJumpTarget(targetId);
        }
      } catch (err) {
        if (reqSessionId === sessionIdRef.current) {
          setError(errorMessage(err) ?? t('chat.olderLoadFailed'));
        }
      } finally {
        if (reqSessionId === sessionIdRef.current && gen === unreadJumpGenerationRef.current) {
          setUnreadJumpLoading(false);
        }
      }
    })();
  }, [api, beginTranscriptSnapshotRead, sessionId, t, visitUnread]);

  // The Workbench canvas creates the session and hands its first message over
  // as router state. Replay it once through the compose path so the agent turn
  // starts. Clear the state afterwards so a manual page refresh (which preserves
  // history state) doesn't resend it.
  useEffect(() => {
    const handoff = pendingInitialMessageHandoff({
      handledSessionId: initialHandledSessionRef.current,
      loadedSessionId: session?.id,
      loading,
      locationState: location.state,
      routeSurfaceActive,
      sessionId,
    });
    if (!handoff) return;
    initialHandledSessionRef.current = handoff.sessionId;
    navigate(location.pathname, { replace: true, state: null });
    void sendMessage(handoff.message);
  }, [
    location.state,
    location.pathname,
    loading,
    session?.id,
    sessionId,
    navigate,
    routeSurfaceActive,
    sendMessage,
  ]);

  // Scoped to the open chat: a write still draining for a session the user has
  // left must not spin the header of the one they are looking at. Either group
  // counts — the header shows ONE saving indicator, and the user is owed it for
  // whichever field they just edited.
  const openSessionId = session?.id ?? '';
  const patchSaving = isRoutePatchSaving(openSessionId) || isMetaPatchSaving(openSessionId);

  // A route or title edit lands on the local row within the click and is
  // persisted behind it. The picker highlight and the title are CONTROLLED by
  // ``session``, so anything this waits for is lag the user reads as a frozen UI
  // (the reason the picker no longer greys itself out either).
  const patch = useCallback(
    (changes: Partial<WorkbenchSession>) => {
      if (!session) return;
      const patchedId = session.id;
      // ``invalidate`` stops a row read that is ALREADY in flight from
      // re-installing the pre-patch row on top of the optimistic one.
      const gate = sessionRowRefreshGateRef.current;
      gate.invalidate();
      applyLocalSession((prev) => (prev && prev.id === patchedId ? { ...prev, ...changes } : prev));
      // The row moves as one; the REQUESTS do not. Fields that overwrite each
      // other belong in one serialized, coalescing, fails-together burst — fields
      // that don't must not be tied to one, so the edit is split into the
      // independent writes it actually is (today: at most a route and a title).
      for (const [group, groupChanges] of bySessionWriteGroup(changes)) {
        // Both the id and the gate travel with the write: a patch waiting to flush
        // belongs to the chat that was open when it was clicked, and the gate is
        // per-session (replaced on navigation), so it must never fence the new
        // chat's reads.
        const opened = sessionPatchWriters[group](patchedId, { changes: groupChanges, gate, group });
        // Record the write against the row it is replacing: what a rejection restores,
        // and what every row arriving from the server has to yield to until this write
        // is answered. ``write`` reports which call OPENED the burst, which is the one
        // that starts the record over.
        recordSessionRowWrite(session, groupChanges, opened, group);
      }
    },
    [session, applyLocalSession, sessionPatchWriters],
  );

  // Session-level actions share the sidebar/mobile row model. A read-only or
  // unauthorized session yields no actions and an inert requestArchive, so the
  // header withdraws the menu rather than offering guaranteed failures.
  const titleFieldRef = useRef<TitleFieldHandle | null>(null);
  const {
    actions: sessionActions,
    archiveDialog: sessionArchiveDialog,
    requestArchive,
    canArchive,
  } = useSessionActions({
    session,
    writable: metadataWritable,
    lifecycleWritable: writable,
    botSession: botConversation,
    // Rename focuses the header's existing click-to-edit title instead of adding
    // a second editor for the same field.
    onRenameStart: () => titleFieldRef.current?.startEditing(),
    onOpenSession: (id) => navigate(`/chat/${encodeURIComponent(id)}`),
    onArchived: () => navigate('/inbox'),
    // The provider cache feeds the sidebar, not this page's own session copy. The
    // write resolves after an await, so only patch if we're still on that session.
    onSessionPatched: (changes, sessionId) => {
      if (sessionId !== sessionIdRef.current) return;
      sessionRowRefreshGateRef.current.invalidate();
      installServerSession((prev) => (prev && prev.id === sessionId ? { ...prev, ...changes } : prev));
      // Pin updates only carry the changed sidebar field. A successful PATCH can
      // race a turn-end row read, so re-read the complete durable projection to
      // keep any newly materialized route in the header.
      void refreshSessionRow();
    },
    archiveHint: ARCHIVE_SHORTCUT_LABEL,
  });

  // ⌘⇧D / Ctrl+Shift+D archives the session being read. It OPENS THE CONFIRM
  // DIALOG — a destructive action never fires straight off a keystroke — and like
  // the shell's ⌘K it wins from inside the composer, because it's a command, not
  // text.
  //
  // Bound only while there IS something to archive: preventDefault on a read-only
  // or still-loading chat would swallow the browser's own ⌘⇧D (bookmark all tabs)
  // and do nothing in return. And "ChatPage is mounted" is not "chat owns the
  // keyboard" — it stays mounted under app windows and dialogs — so a keystroke
  // belonging to a foreground surface is left to that surface (Codex).
  useRouteSurfaceWindowEvent('keydown', (event) => {
    if (!isArchiveSessionKeydown(event, event.target as Element | null)) return;
    event.preventDefault();
    requestArchive();
  }, canArchive);

  // A keydown inside the Show Page iframe never reaches this window, so the same
  // chord is bound to the frame's own document while it is mounted — otherwise the
  // shortcut silently dies as soon as the user clicks into the page they asked for.
  useEffect(() => {
    if (!canArchive || !routeSurfaceActive) return;
    const frame = showPageFrameRef.current;
    if (!frame) return;
    return bindFrameChord(frame, (event) => isArchiveSessionChord(event), requestArchive);
  }, [canArchive, requestArchive, routeSurfaceActive, showPageActive, showPageUrl]);

  // Ordered media-proxy image URLs across the whole session — feeds the lightbox
  // so it pages left/right through every image, in render order (each message's
  // attachments first, then any inline images in its text).
  const sessionImages = useMemo(() => {
    const urls: string[] = [];
    const seen = new Set<string>();
    const push = (u: string) => {
      if (u && isProxyMediaUrl(u) && !seen.has(u)) {
        seen.add(u);
        urls.push(u);
      }
    };
    // ``messages`` is the transcript alone — the queue is separate state — so the
    // gallery keeps containing delivered images only, and a queued preview stays
    // the isolated single-image view it opens as.
    for (const m of messages) {
      for (const u of extractMessageImageUrls(m)) push(u);
    }
    return urls;
  }, [messages]);

  // Agent Activity chips are positioned relative to a transcript message: 'before'
  // it (done/failed, hugging the reply) or 'after' it (interrupted, below the
  // trigger). Both keyed by anchor id → array (a message can have both, e.g. a done
  // chip before it and an agent-initiated interrupted chip after it). A null anchor
  // (degenerate no-prior-message case) renders at the TOP — never the tail, which
  // belongs exclusively to the live running card.
  const activityByAnchor = useMemo(() => {
    const before = new Map<string, ActivityGroup[]>();
    const after = new Map<string, ActivityGroup[]>();
    const top: ActivityGroup[] = [];
    for (const group of activityGroups) {
      if (!group.anchorMessageId) {
        top.push(group);
        continue;
      }
      const map = group.anchorPosition === 'before' ? before : after;
      const list = map.get(group.anchorMessageId);
      if (list) list.push(group);
      else map.set(group.anchorMessageId, [group]);
    }
    return { before, after, top };
  }, [activityGroups]);
  // Lazy-load a group's rows from the endpoint (history chips arrive as summary
  // only). On failure, record an error so the chip offers retry instead of showing
  // a misleading "no activity" empty state.
  const loadActivityDetail = useCallback(
    (group: ActivityGroup) => {
      if (!sessionId || loadingActivity[group.id]) return;
      const sid = sessionId;
      setLoadingActivity((prev) => ({ ...prev, [group.id]: true }));
      setActivityError((prev) => (prev[group.id] ? { ...prev, [group.id]: false } : prev));
      api
        .getSessionActivityGroup(sid, group.id)
        .then((wire) => {
          if (sid !== sessionIdRef.current) return;
          const full = groupFromWire(wire);
          setActivityGroups((prev) =>
            prev.map((g) => (g.id === group.id ? { ...g, rows: full.rows ?? [] } : g)),
          );
        })
        .catch(() => {
          if (sid === sessionIdRef.current) setActivityError((prev) => ({ ...prev, [group.id]: true }));
        })
        .finally(() => {
          setLoadingActivity((prev) => ({ ...prev, [group.id]: false }));
        });
    },
    [api, sessionId, loadingActivity],
  );
  // Toggle a chip open/closed; lazy-load its rows on first expand (live-completed
  // groups already carry their rows, so no fetch there).
  const toggleActivityGroup = useCallback(
    (group: ActivityGroup) => {
      const willExpand = !expandedActivity[group.id];
      setExpandedActivity((prev) => ({ ...prev, [group.id]: willExpand }));
      if (willExpand && !group.rows) loadActivityDetail(group);
    },
    [expandedActivity, loadActivityDetail],
  );

  // A direct session→session switch reuses this ChatPage instance. Until the
  // current row arrives, the state can still hold the previous row or be empty
  // while a newer recovery read supersedes bootstrap. Neither means not-found.
  const viewState = chatSessionViewState({
    routeSessionId: sessionId ?? '',
    loadedSessionId: session?.id ?? null,
    hydratedTranscriptSessionId,
    failedBootstrapSessionId,
    snapshotSessionId: chatSnapshotView?.sessionId ?? null,
  });
  const agentDisplayName = session ? sessionAgentDisplayName(session, agents, t('common.removedAssistant')) : '';
  const conversationBot = botConversation ? botForSession(sessionId) : undefined;
  const isBotTarget = Boolean(
    conversationBot
    || (botConversation
      && !session?.project_id
      && (session?.metadata?.kind === 'bot' || session?.metadata?.kind === 'main')),
  );
  // A Bot's conversation reads like talking to a person while its "Hide details"
  // is on (docs/plans/bots.md D5): on unless the Bot turned it off, including
  // before the Bot list has answered. Anything else shows what it always has.
  const details = botConversation
    ? conversationDetails(conversationBot?.hide_details ?? true, showAgentActivity)
    : { executionProcess: showAgentActivity, harnessMessages: true, backgroundTasks: true };
  const transcriptScrollRef = useRef<HTMLDivElement | null>(null);
  const handleLoadFindAroundWindow = useCallback(
    (windowSlice: { messages: WorkbenchMessage[]; nextBeforeId: string | null; historicalWindow: boolean }) => {
      // Advance transcript snapshot ownership so any in-flight close-time reloadLatestMessages
      // cannot overwrite a newly loaded Find window if Find was reopened before it settled.
      if (sessionIdRef.current) {
        beginTranscriptSnapshotRead(sessionIdRef.current)();
      }
      setMessages(windowSlice.messages);
      deepLinkWindowHandledRef.current = windowSlice.historicalWindow;
      setOlderCursor(windowSlice.nextBeforeId);
      setHistoricalWindow(windowSlice.historicalWindow);
    },
    [beginTranscriptSnapshotRead],
  );
  const handleFindFocusFallback = useCallback(() => {
    const surface = chatSurfaceRef.current;
    if (!surface) return;
    const composerInput = surface.querySelector<HTMLElement>(
      '[data-composer-input="true"], [contenteditable="true"], textarea:not([disabled])',
    );
    composerInput?.focus({ preventScroll: true });
  }, []);
  const chatFind = useChatFind({
    sessionId,
    messages: transcriptRows,
    storedMessages: messages,
    olderCursor,
    showHarnessMessages: details.harnessMessages,
    showPageActive,
    historicalWindow,
    followingTailRef,
    transcriptScrollRef,
    onLoadAroundWindow: handleLoadFindAroundWindow,
    onReloadLatest: reloadLatestMessages,
    onFocusFallback: handleFindFocusFallback,
  });
  useEffect(() => {
    cancelFindForSendRef.current = chatFind.clearSavedReadingPosition;
  }, [chatFind.clearSavedReadingPosition]);
  const conversationBotName = conversationBot
    ? botDisplayName(conversationBot)
    : botConversation ? session?.title?.trim() || t('bots.mainDefaultName') : null;
  const [resetDialogSessionId, setResetDialogSessionId] = useState<string | null>(null);
  const [resetBusy, setResetBusy] = useState(false);
  const [resetError, setResetError] = useState<{ sessionId: string; message: string } | null>(null);
  const [unsupportedResetSessionIds, setUnsupportedResetSessionIds] = useState<Set<string>>(() => new Set());
  const resetBusyRef = useRef(false);

  const canResetConversation = Boolean(
    session
    && conversationBot
    && writable
    && canManageBots
    && isBotResetSupported(session, agents, unsupportedResetSessionIds),
  );
  const resetDialogOpen = Boolean(session && conversationBot && writable && canManageBots && resetDialogSessionId === session.id);
  const activeResetError = resetError && session && resetError.sessionId === session.id ? resetError.message : null;

  const loadedSessionId = session?.id ?? null;
  const openResetDialog = useCallback(() => {
    if (!loadedSessionId) return;
    setResetError(null);
    setResetDialogSessionId(loadedSessionId);
  }, [loadedSessionId]);

  const handleJumpToLatest = useCallback(() => {
    chatFind.clearSavedReadingPosition();
    cancelPendingUnreadJump();
  }, [chatFind.clearSavedReadingPosition, cancelPendingUnreadJump]);
  const handleJumpHandled = useCallback(() => setJumpTarget(null), []);
  const handleUnreadJumpHandled = useCallback(() => setUnreadJumpTarget(null), []);
  const handleToggleActivityCard = useCallback(() => setActivityCardExpanded((v) => !v), []);
  const handleEnableActivity = useCallback(() => setAgentActivityVisibility(true), [setAgentActivityVisibility]);
  const handleDisableActivity = useCallback(() => setAgentActivityVisibility(false), [setAgentActivityVisibility]);
  const handleComposerSend = useCallback(
    (
      text: string,
      attachments: Parameters<typeof sendMessage>[1],
      references: Parameters<typeof sendMessage>[3],
      metadata: Parameters<typeof sendMessage>[2],
    ) => sendMessage(text, attachments, metadata, references, { fromComposer: true }),
    [sendMessage],
  );
  const focusComposerInput = useCallback(() => composerRef.current?.focusInput(), []);

  const transcriptFind = useMemo(
    () =>
      chatFind.open
        ? {
            query: chatFind.query,
            activeMatch: chatFind.activeMatch,
            matchedMessageIds: chatFind.matchedMessageIds,
            scrollNonce: chatFind.scrollNonce,
          }
        : undefined,
    [chatFind.open, chatFind.query, chatFind.activeMatch, chatFind.matchedMessageIds, chatFind.scrollNonce],
  );
  const transcriptFindOverlay = useMemo(
    () =>
      chatFind.open ? (
        <>
          <ChatFindBar
            variant="desktop"
            query={chatFind.query}
            onQueryChange={chatFind.setQuery}
            currentMatch={chatFind.currentMatch}
            totalMatches={chatFind.totalMatches}
            searching={chatFind.searching}
            focusNonce={chatFind.focusNonce}
            onStep={chatFind.step}
            onClose={chatFind.closeFind}
          />
          {chatFind.loadingOlder && <ChatFindLoadingPill />}
        </>
      ) : null,
    [
      chatFind.open,
      chatFind.query,
      chatFind.setQuery,
      chatFind.currentMatch,
      chatFind.totalMatches,
      chatFind.searching,
      chatFind.focusNonce,
      chatFind.step,
      chatFind.closeFind,
      chatFind.loadingOlder,
    ],
  );
  // The in-chat ways to the Settings switch stay only where it decides what shows.
  const offersActivitySwitch = canEditAgentActivityVisibility && details.harnessMessages;
  const transcriptActivity = useMemo(
    () => ({
      enabled: details.executionProcess,
      beforeAnchor: activityByAnchor.before,
      afterAnchor: activityByAnchor.after,
      topGroups: activityByAnchor.top,
      liveRows,
      liveStartedAt,
      cardExpanded: activityCardExpanded,
      onToggleCard: handleToggleActivityCard,
      onEnable: offersActivitySwitch ? handleEnableActivity : undefined,
      onDisable: offersActivitySwitch ? handleDisableActivity : undefined,
      expanded: expandedActivity,
      loading: loadingActivity,
      error: activityError,
      onToggleGroup: toggleActivityGroup,
      onRetryGroup: loadActivityDetail,
      showToolCalls,
      onToggleTools: toggleToolCalls,
    }),
    [
      details.executionProcess,
      activityByAnchor,
      liveRows,
      liveStartedAt,
      activityCardExpanded,
      handleToggleActivityCard,
      offersActivitySwitch,
      handleEnableActivity,
      handleDisableActivity,
      expandedActivity,
      loadingActivity,
      activityError,
      toggleActivityGroup,
      loadActivityDetail,
      showToolCalls,
      toggleToolCalls,
    ],
  );
  const canShowTranscriptFooter = Boolean(sessionId && !readOnly && capabilities.can_use_vault_secrets);
  const transcriptFooter = useMemo(
    () =>
      canShowTranscriptFooter ? (
        <VaultChatRequests
          requests={footerVaultRequests}
          onResolved={refreshVaultRequests}
          onOffscreenApprovalsChange={setOffscreenApprovals}
        />
      ) : null,
    [canShowTranscriptFooter, footerVaultRequests, refreshVaultRequests],
  );
  const conversationBotAvatar = conversationBot?.avatar ?? null;
  const sessionTitle = session?.title ?? null;
  const composeVoiceTarget = useMemo<VoiceTarget>(
    () =>
      conversationBotName
        ? { name: conversationBotName, avatar: conversationBotAvatar }
        : {
            name: sessionTitle || t('chat.untitled'),
            title: t('voice.composer.toSession', { title: sessionTitle || t('chat.untitled') }),
          },
    [conversationBotName, conversationBotAvatar, sessionTitle, t],
  );
  const showRoutePickerSkeleton = Boolean(chatSnapshotView?.partial && !session?.agent_name);
  const canShowRoutePicker = Boolean(writable && !(isBotTarget && !canManageBots));
  const composeActions = useMemo(
    () =>
      !canShowRoutePicker || !session ? null : showRoutePickerSkeleton ? (
        // Opened from a list that does not say which Agent the chat runs on:
        // the picker's place holds a block until the bootstrap names it.
        <Skeleton data-route-picker-skeleton className="h-6 w-36 rounded-full" />
      ) : (
        <ChatRoutePicker
          session={session}
          agents={agents}
          defaultAgentName={defaultAgentName}
          onPatch={patch}
          patchSaving={patchSaving}
          working={working}
          lockAgent={botConversation}
          shortcutEnabled={voiceShortcutCanStart}
          onReturnFocus={focusComposerInput}
        />
      ),
    [
      canShowRoutePicker,
      showRoutePickerSkeleton,
      session,
      agents,
      defaultAgentName,
      patch,
      patchSaving,
      working,
      botConversation,
      voiceShortcutCanStart,
      focusComposerInput,
    ],
  );

  const handleResetDialogOpenChange = useCallback((next: boolean) => {
    if (resetBusyRef.current) return;
    if (!next) {
      setResetDialogSessionId(null);
      setResetError(null);
    }
  }, []);

  const handleConfirmReset = useCallback(async () => {
    if (!session || resetBusyRef.current) return;
    const targetSessionId = session.id;
    resetBusyRef.current = true;
    setResetBusy(true);
    setResetError(null);
    try {
      const result = await requestResetConversation(targetSessionId);
      if (sessionIdRef.current !== targetSessionId) return;
      if (result.ok) {
        setResetDialogSessionId(null);
        setResetError(null);
        if (historicalWindowRef.current) {
          void reloadLatestMessages();
        } else {
          appendMessage({
            id: result.message_id,
            scope_id: session.scope_id ?? '',
            session_id: result.session_id,
            platform: 'avibe',
            author: 'system',
            type: 'notify',
            source: 'system',
            author_id: null,
            author_name: null,
            native_message_id: null,
            parent_native_message_id: null,
            text: '',
            content: {},
            metadata: { event: 'conversation_reset' },
            created_at: result.reset_at,
            updated_at: result.reset_at,
            delivered_at: result.reset_at,
            read_at: result.reset_at,
          });
        }
        activityRecoverySeqRef.current += 1;
        void syncTurnState();
        return;
      }
      if (result.reason === 'unsupported') {
        setUnsupportedResetSessionIds((prev) => {
          if (prev.has(targetSessionId)) return prev;
          const next = new Set(prev);
          next.add(targetSessionId);
          return next;
        });
      }
      setResetError({ sessionId: targetSessionId, message: t(resetConversationErrorKey(result.reason)) });
    } finally {
      resetBusyRef.current = false;
      setResetBusy(false);
    }
  }, [session, appendMessage, reloadLatestMessages, syncTurnState, t]);

  const observationAgentName = conversationBotName ?? agentDisplayName;
  useLiveActivityObservation(routeSurfaceActive && observationAgentName && session && session.id === sessionId && viewState !== 'loading' && viewState !== 'failed' ? {
    sessionId: session.id,
    agentName: observationAgentName,
    sessionTitle: botConversation ? null : session.title || t('chat.untitled'),
    running: runtimeState.foreground === 'running',
  } : { sessionId: null });
  if (!sessionId) return <ChatMissing onBack={goBack} />;
  // Nothing is known of this chat yet, not even its row (opened by a link, or
  // before any list has it): a skeleton of the whole chat, never a spinner.
  if (viewState === 'loading') return <ChatPageSkeleton onBack={goBack} />;

  if (viewState === 'failed' || !session) {
    // A notification can outlive its chat. Its tap lands in the Inbox, not on an error.
    if (viewState === 'failed' && openedFromNotification && unavailableSessionId === sessionId) {
      return <Navigate to="/inbox" replace />;
    }
    return (
      <div className="mx-auto flex w-full max-w-3xl flex-col gap-4 py-8">
        <button
          type="button"
          onClick={goBack}
          className="inline-flex items-center gap-1.5 text-[12px] text-cyan-ink hover:underline"
        >
          <ArrowLeft className="size-3.5" />
          {t('chat.back')}
        </button>
        <div className="rounded-md border border-destructive/40 bg-destructive/[0.06] px-3 py-2 text-[12px] text-destructive-ink">
          {error ?? t('chat.notFound')}
        </div>
      </div>
    );
  }

  // A runtime-owned row never inherits the default Agent, so it borrows no avatar from it.
  const agentBackend = sessionAgentBackend(session, agents, readOnlyReason === 'system' ? null : defaultAgentName);
  // Harness input waiting for its Turn is hidden with the delivered Harness rows;
  // what the user sent, and anything else, stays in the strip. Only the rows drawn
  // change: Send now still acts on the real queue head.
  const shownQueueRows = details.harnessMessages
    ? stripRows
    : stripRows.filter((row) => chatRowKind(row).kind !== 'harness');

  return (
    // Fill the viewport so the transcript is the only scrolling region and
    // the compose bar genuinely anchors to the bottom. The outer AppShell
    // wraps every route in py-5/px-4 (mobile) and py-8/px-10 (desktop); we
    // cancel BOTH axes with negative margins so the header and compose bar
    // run edge-to-edge instead of leaving the page background showing
    // through on the left and right (regression feedback #4/#5).
    //
    // Height: on desktop the shell has no top bar (the mobile header is
    // ``md:hidden``) and ``-my-8`` already cancels the py-8, so the chat starts
    // at the viewport top — it must be a full ``100dvh`` tall. The previous
    // ``calc(100dvh-4rem)`` double-subtracted the (already-cancelled) padding
    // and left a 4rem dead gap below the compose bar. On mobile the sticky
    // the 44px mobile header owns the safe-area inset inside this surface.
    <ImageViewerProvider images={sessionImages}>
      <FileViewerProvider>
      {/* Attachment cards keep their metadata with this conversation (lib/localStore). */}
      <MediaSessionContext.Provider value={sessionId ?? null}>
      <VaultProvisionDialogProvider
        key={sessionId ?? 'no-session'}
        requests={vaultRequests}
        onResolved={refreshVaultRequests}
        onProvisionRequestHidden={markVaultRequestHidden}
        onProvisionRequestDenied={denyVaultProvisionRequest}
        disabled={!writable}
      >
      {/* Mobile: a FIXED full-screen flex column (the AppShell brand header is
          hidden on chat) so the composer has NO scrollable ancestor — that is what
          let iOS fling it off the top. useIosKeyboardInset then sizes this surface
          to the visible area above the keyboard once it settles, so the composer
          stays glued to the keyboard. Desktop/iPad: revert to the in-flow layout
          sized to --app-vvh (the visual-viewport var handles the soft keyboard
          there). */}
      <div
        ref={chatSurfaceRef}
        style={windowChrome ? { paddingTop: 'var(--desktop-chat-toolbar-h)' } : undefined}
        className="fixed inset-x-0 bottom-0 top-[var(--macos-stale-login-session-notice-h,0px)] z-40 flex flex-col bg-background md:relative md:inset-auto md:z-auto md:-mx-10 md:-my-8 md:h-[var(--app-vvh)] md:bg-transparent"
        onKeyDown={annotation.handleShortcutKeyDown}
        onPointerDownCapture={focusCanvas}
        {...fileDropHandlers}
      >
        {/* Drag-and-drop overlay: shown while files hover anywhere over the chat
            surface. ``pointer-events-none`` lets the drag events bubble to this
            container, whose drop handler stages them on the composer. */}
        {fileDragging && (
          <div className="pointer-events-none absolute inset-0 z-10 m-2 flex items-center justify-center rounded-2xl border-2 border-dashed border-mint/60 bg-background/85 backdrop-blur-sm md:m-3">
            <div className="flex flex-col items-center gap-2 text-mint-ink">
              <UploadCloud className="size-7" />
              <span className="text-[13px] font-medium">{t('chat.compose.dropOverlay')}</span>
            </div>
          </div>
        )}
        <ChatHeaderBar
          session={session}
          agents={agents}
          defaultAgentName={defaultAgentName}
          onPatch={patch}
          onBack={goBack}
          showPageMode={showPageActive}
          showPageBusy={showPageBusy}
          onToggleShowPage={toggleShowPage}
          onPrepareShowPageLaunch={prepareShowPageLaunch}
          onShowPageVisibilityChange={handleShowPagePayload}
          onShareOpenChange={setShareOpen}
          annotation={annotation}
          onAnnotateOpenChange={setAnnotateOpen}
          readOnlyReason={readOnlyReason}
          writable={writable}
          showPageAccess={showPageAccess}
          canOpenShowPage={canOpenShowPage}
          canManageShowPage={canManageShowPage}
          canReadShowPageDetail={canCreateShowPage}
          canManageInstance={capabilities.can_manage_instance}
          canPinToDock={capabilities.can_chat}
          sessionActions={sessionActions}
          onOpenFind={chatFind.openFind}
          onResetConversation={canResetConversation ? openResetDialog : undefined}
          titleFieldRef={titleFieldRef}
        />

      {showPageActive && showPageUrl && (
        // The session's authenticated /show/<id>/ author surface fills the chat area while the
        // header bar stays. The chat surface below is kept mounted but hidden.
        //
        // Sandbox is deliberately LIGHT: `allow-same-origin` is required (the page
        // authenticates with the workbench cookie + runs its own same-origin
        // fetches/WebSocket), and it intentionally also keeps the page able to
        // reach the parent — a Show Page interacting with the surrounding
        // workbench is a wanted (if not-yet-promoted) capability. Real isolation
        // would need a separate origin, which we won't do (Show Pages are part of
        // the product). The agent already has full machine access, so frontend
        // isolation isn't the security boundary anyway. We still drop the exotic
        // capabilities the page never needs (top navigation, pointer lock, etc.).
        <iframe
          ref={setShowPageIframe}
          onLoad={annotation.handleIframeLoad}
          title={t('chat.showPage.title')}
          data-avibe-show-session={sessionId}
          src={showPageUrl}
          sandbox="allow-scripts allow-same-origin allow-forms allow-popups allow-popups-to-escape-sandbox allow-modals allow-downloads"
          allow="clipboard-write"
          className={clsx(
            'min-h-0 w-full flex-1 border-0 bg-background',
            (shareOpen || annotateOpen) && 'pointer-events-none',
          )}
        />
      )}

      {/* Chat surface stays MOUNTED while the Show Page is shown — just hidden —
          so unsent composer text + staged attachments survive the toggle instead
          of being discarded on unmount. */}
      <div className={clsx('flex min-h-0 flex-1 flex-col', showPageActive && 'hidden')}>
        {chatFind.open && (
          <ChatFindBar
            variant="phone"
            query={chatFind.query}
            onQueryChange={chatFind.setQuery}
            currentMatch={chatFind.currentMatch}
            totalMatches={chatFind.totalMatches}
            searching={chatFind.searching}
            focusNonce={chatFind.focusNonce}
            onStep={chatFind.step}
            onClose={chatFind.closeFind}
          />
        )}
        {error && (
          <div role="alert" className="motion-appear mx-auto mt-3 w-full max-w-[1080px] break-words rounded-md border border-destructive/40 bg-destructive/[0.06] px-3 py-2 text-[12px] text-destructive-ink">
            {error}
          </div>
        )}
        {offlineSessionId === sessionId && <ChatOfflineNotice />}
        <Transcript
          externalScrollRef={transcriptScrollRef}
          find={transcriptFind}
          findOverlay={transcriptFindOverlay}
          messages={transcriptRows}
          isLiveMessage={isLiveMessage}
          skeleton={Boolean(chatSnapshotView?.partial)}
          pendingIds={pendingRowIds}
          sentRowFollow={sentRowFollow}
          session={session}
          agentDisplayName={agentDisplayName}
          agentBackend={agentBackend}
          agents={agents}
          working={working}
          modelRecovery={runtimeState.model_recovery}
          hasOlder={!!olderCursor}
          historyGap={historyGap}
          loadingOlder={loadingOlder}
          onLoadOlder={loadOlderMessages}
          needsLatestReload={historicalWindow}
          onReloadLatest={reloadLatestMessages}
          onJumpToLatest={handleJumpToLatest}
          jumpTarget={jumpTarget}
          onJumpHandled={handleJumpHandled}
          unreadDividerMessageId={visitUnread?.sessionId === sessionId ? visitUnread.firstUnreadMessageId : null}
          unreadJumpCount={visitUnread?.sessionId === sessionId ? visitUnread.count : 0}
          unreadJumpLoading={unreadJumpLoading}
          onJumpToUnread={handleJumpToUnread}
          unreadJumpTarget={unreadJumpTarget}
          onUnreadJumpHandled={handleUnreadJumpHandled}
          unreadHydrated={hydratedTranscriptSessionId === sessionId}
          highlightedId={highlightedId}
          messageFontSize={messageFontSize}
          onQuickReply={handleQuickReply}
          onFailureRetry={handleFailureRetry}
          onResetConversation={canResetConversation ? openResetDialog : undefined}
          provisionRequestsByMessage={provisionPlacement.byMessageId}
          onVaultRequestResolved={refreshVaultRequests}
          onQuoteSelection={quoteSelectionToComposer}
          onAskInNewSession={askInNewSession}
          readOnly={!writable}
          followingTailRef={followingTailRef}
          showHarnessMessages={details.harnessMessages}
          activity={transcriptActivity}
          footer={transcriptFooter}
        />
        <ActivityStrip
          state={runtimeState}
          sessionId={sessionId ?? ''}
          enabled={bannerEnabled === true && details.backgroundTasks}
          inBotConversation={botConversation}
        />
        {/* Archive reclaims all unsent input (queued rows, pending rows, draft),
            so an archived chat loads with an empty queue. A stale tab can still be
            holding pre-archive rows, and every button here writes: Send now POSTs
            the flush, Recall appends into the disabled composer. */}
        {writable && <PendingSendLine rows={undecidedSendRows} />}
        {writable && (
          <QueueStrip
            queue={queueRows}
            rows={shownQueueRows}
            pendingIds={pendingRowIds}
            onRemove={removeQueued}
            onRecall={recallQueued}
            onSendNow={sendQueueNow}
            sendingNow={sendingQueueNow}
            botName={conversationBotName}
          />
        )}
        {sessionId && !readOnly && capabilities.can_use_vault_secrets && pendingApprovals.length > 0 ? (
          <VaultApprovalFloat offscreen={offscreenApprovals} pending={pendingApprovals} onResolved={refreshVaultRequests} />
        ) : null}
        {/* key by session so the composer remounts per session — its draft-seeding
            + local value reset, instead of carrying across sessions (Codex P2).
            One mount per session: a chat painted from its snapshot keeps the same
            composer when the bootstrap lands, and the bootstrap's draft reaches it
            only while the reader has not touched it (see Composer ``initialDraft``). */}
        <AttachmentDownloadAnchor>
        {(writable || readOnlyReason !== null) && <Compose
          key={sessionId}
          composerRef={composerRef}
          readVoiceContext={readVoiceContext}
          onSend={handleComposerSend}
          onStop={isBotTarget && !canManageBots ? undefined : stopMessage}
          busy={working}
          sessionId={sessionId ?? ''}
          initialDraft={initialDraft}
          onDraftChange={onDraftChange}
          onSearchAgents={searchAgents}
          onSearchSessions={searchSessions}
          readOnlyReason={readOnlyReason}
          botName={conversationBotName}
          voiceTarget={composeVoiceTarget}
          // Hidden with the rest of the chat surface in Show Page mode, which is
          // also where the header used to withdraw the picker. A Bot's route is
          // owner-only (PATCH /api/sessions/<bot_id> returns 403 otherwise).
          actions={composeActions}
        />}
        </AttachmentDownloadAnchor>
      </div>
      {/* Archive confirm — mounted at the chat surface (not inside the header's
          popover) so the ⌘⇧D chord can open it in Show Page mode too. */}
      {sessionArchiveDialog}
      {conversationBotName && (
        <ResetConversationDialog
          open={resetDialogOpen}
          onOpenChange={handleResetDialogOpenChange}
          botName={conversationBotName}
          busy={resetBusy}
          confirmDisabled={session ? unsupportedResetSessionIds.has(session.id) : false}
          error={activeResetError}
          onConfirm={handleConfirmReset}
        />
      )}
      </div>
      </VaultProvisionDialogProvider>
      </MediaSessionContext.Provider>
      </FileViewerProvider>
    </ImageViewerProvider>
  );
};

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
}> = ({ item, onRemove, onRecall, inBotConversation = false, pending = false }) => {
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
        pending && 'opacity-60',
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
const ActivityStrip: React.FC<{
  state: SessionRuntimeState;
  sessionId: string;
  enabled: boolean;
  inBotConversation: boolean;
}> = ({ state, sessionId, enabled, inBotConversation }) => {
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
};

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
const PendingSendLine: React.FC<{ rows: WorkbenchMessage[] }> = ({ rows }) => {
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
};

/** Hold reasons that mean "no model to run on" (modules/agents/model_hub.py), not a failed start. */
const NO_MODEL_RETRY_REASONS: ReadonlySet<string> = new Set(['model_supply_refusal', 'model_hub_disabled']);

export const QueueStrip: React.FC<{
  queue: WorkbenchMessage[];
  onRemove: (id: string) => void;
  onRecall: (item: WorkbenchMessage) => void;
  onSendNow: () => void;
  sendingNow?: boolean;
  /** A Bot's conversation, by the Bot's name. The user's messages there are P1
   *  (docs/plans/bots.md D4): a row here is one still being steered in, or one
   *  the Bot's Turn refused, which reaches the Bot when that Turn ends. The strip
   *  says so, as not delivered yet, and never calls it a queue. */
  botName?: string | null;
  /** Rows the reader just sent that the server has not queued yet. */
  pendingIds?: ReadonlySet<string>;
  /** The rows drawn, when some of `queue` is hidden (a Bot's queued Harness input
   *  with "Hide details" on, docs/plans/bots.md D5). Send now keeps reading the
   *  whole `queue`: it promotes the real head, which may be a hidden row. */
  rows?: WorkbenchMessage[];
}> = ({ queue, onRemove, onRecall, onSendNow, sendingNow = false, botName = null, pendingIds = NO_PENDING_ROWS, rows = queue }) => {
  const { t } = useTranslation();
  if (rows.length === 0 || queue.length === 0) return null;
  const held = rows.filter((item) => item.requires_explicit_retry === true);
  const retryRequired = held.length > 0;
  // An input held because its Agent cannot run, whose notice offers Continue on Vibey
  // (``agent_unavailable``), is continued there rather than by fixing a startup error.
  // Any other hold keeps the general guidance, so the special copy needs every hold to
  // share the reason.
  const agentUnavailable = retryRequired && held.every((item) => item.retry_reason === 'agent_unavailable');
  // An input held because there is no model to run it on (``model_supply_refusal``, or the
  // operator switched the Model Hub off) did not crash: it waits for a model. Where Models is
  // the fix, the strip offers it beside Send now to a reader who can open it.
  const noModel = retryRequired && held.every((item) => NO_MODEL_RETRY_REASONS.has(String(item.retry_reason)));
  const offerModels = noModel && held.every((item) => item.retry_reason === 'model_supply_refusal');
  const headFenced = isQueueDeliveryFenced(queue[0]);
  const reconciling = queue[0].state === 'reconciling_steer';
  const busy = sendingNow || headFenced;
  // Rows still being sent are not the server's yet: with nothing else there,
  // there is nothing to send now.
  const nothingQueued = queue.every((item) => pendingIds.has(item.id));
  const buttonBusy = sendingNow || (headFenced && !reconciling);
  const waiting = rows.some((item) => !isQueueDeliveryFenced(item));
  const title = retryRequired
    ? t(noModel ? 'chat.queue.waitingForModel' : 'chat.queue.retryRequired', { count: rows.length })
    : botName
      ? t(waiting ? 'bots.conversation.notDelivered' : 'bots.conversation.delivering', { count: rows.length })
      : t('chat.queue.title', { count: rows.length });
  return (
    <div className="motion-appear shrink-0 px-4 md:px-8">
      <div className="mx-auto w-full max-w-[1080px] rounded-xl border border-cyan/25 bg-cyan/[0.04] p-2">
        <div className="flex items-center justify-between px-1 pb-1.5">
          <span className="inline-flex items-center gap-1.5 font-mono text-[10px] font-bold uppercase tracking-[0.1em] text-cyan-ink">
            <Clock className="size-3" />
            {title}
          </span>
          <span className="inline-flex items-center gap-1">
          {offerModels && <QueueOpenModels />}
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
                {reconciling ? (
                  <Info className="size-3.5" aria-hidden="true" />
                ) : (
                  <Loader2 className="size-3.5 animate-spin" aria-hidden="true" />
                )}
                {t(reconciling ? 'chat.queue.confirmingNow' : 'chat.queue.sendingNow')}
              </>
            ) : (
              t('chat.queue.sendNow')
            )}
          </Button>
          </span>
        </div>
        {reconciling && (
          <p role="status" className="px-1 pb-1.5 text-[11px] text-muted">{t('chat.queue.sendReconciling')}</p>
        )}
        {retryRequired && (
          <p className="px-1 pb-1.5 text-[11px] text-muted">
            {t(agentUnavailable
              ? 'chat.queue.retryHintAgentUnavailable'
              : noModel ? 'chat.queue.retryHintNoModel' : 'chat.queue.retryHint')}
          </p>
        )}
        {/* Why the user's own message is still here: the Bot's Turn refused it. A
            message from another Bot or Agent waits behind the user's by design. */}
        {botName && !retryRequired && rows.some((item) => item.source === 'user' && !isQueueDeliveryFenced(item)) && (
          <p className="px-1 pb-1.5 text-[11px] text-muted">{t('bots.conversation.notDeliveredHint', { name: botName })}</p>
        )}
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
            />
          ))}
        </div>
      </div>
    </div>
  );
};

interface ComposeProps {
  composerRef: React.Ref<ComposerHandle>;
  /** The live route picker for the composer's action row; null when read-only. */
  actions: React.ReactNode;
  readVoiceContext: ComposerProps['readVoiceContext'];
  onSend: (text: string, attachments?: ComposerAttachment[], references?: MentionReference[], metadata?: Record<string, unknown>) => void;
  onStop?: () => void;
  busy: boolean;
  sessionId: string;
  initialDraft: string | null;
  onDraftChange: (text: string) => void;
  onSearchAgents: ComposerProps['onSearchAgents'];
  onSearchSessions: ComposerProps['onSearchSessions'];
  // Read-only session: the composer is inert and explains why — which is the reason
  // this is the REASON and not a boolean. "Archived, read-only" is the wrong sentence
  // on a runtime-owned row that was never archived.
  readOnlyReason: SessionReadOnlyReason | null;
  /** A Bot's conversation: the Bot's name, for the "working" placeholder. */
  botName?: string | null;
  /** Who a message spoken by holding the composer goes to. */
  voiceTarget: VoiceTarget;
}

const Compose = memo(function Compose({ composerRef, actions, readVoiceContext, onSend, onStop, busy, sessionId, initialDraft, onDraftChange, onSearchAgents, onSearchSessions, readOnlyReason, botName, voiceTarget }: ComposeProps) {
  const { t } = useTranslation();
  const readOnly = readOnlyReason !== null;
  return (
    // shrink-0 pins the bar at the bottom of the fixed-height chat container; the
    // gradient fades the transcript out behind it (no opaque band / hard border)
    // so the input sits close to the bottom edge. The input row is the shared
    // <Composer>, also used by the Workbench home.
    <div
      className="shrink-0 px-4 pb-[max(1rem,env(safe-area-inset-bottom))] pt-3 md:px-8 md:pb-4"
      style={{ background: 'linear-gradient(to top, var(--background) 65%, transparent)' }}
    >
      <Composer
        ref={composerRef}
        onSend={onSend}
        onStop={onStop}
        busy={busy}
        sessionId={sessionId}
        initialDraft={initialDraft}
        onDraftChange={onDraftChange}
        onSearchAgents={onSearchAgents}
        onSearchSessions={onSearchSessions}
        readVoiceContext={readVoiceContext}
        layout="stacked"
        actions={actions}
        // Read-only archived session: reuse the composer's own disabled +
        // placeholder props rather than swapping in a notice bar. ``busy`` is NOT
        // reliably false here — archive commits before the controller turn is
        // cancelled, and this page bootstraps ``working`` from the controller's
        // turn state — so the composer itself suppresses the busy branch while
        // ``disabled`` (``busyControls``), which is what keeps Stop off an archived
        // chat and lets this placeholder win. autoFocus is dropped so opening an
        // archived chat doesn't pop the keyboard on an inert box.
        disabled={readOnly}
        placeholder={
          readOnlyReason === 'system'
            ? // A runtime-owned row (the workspace-notifications session): the server
              // answers ``403 reserved_session`` here, so say what it receives rather
              // than "archived", which it is not.
              t('chat.compose.placeholderSystem')
            : readOnlyReason === 'archived'
              ? t('chat.compose.placeholderArchived')
              : botName
                ? t('bots.conversation.placeholder', { name: botName })
                : undefined
        }
        // A Bot takes the user's message into the Turn it is on (docs/plans/bots.md
        // D4), so its conversation names who is working and promises no queue.
        busyPlaceholder={botName ? t('bots.conversation.working', { name: botName }) : undefined}
        busySendsNow={botName != null}
        // Where a hold would record, the Bot's line also names the gesture.
        holdPlaceholder={botName ? t('voice.composer.botPlaceholder', { name: botName }) : undefined}
        voiceTarget={voiceTarget}
        autoFocus={!readOnly}
      />
    </div>
  );
});

interface TitleFieldHandle {
  startEditing: () => void;
}

// A Bot's empty conversation is the Bot greeting the user in its own voice: there
// is no automatic self-introduction, so this is what the user reads first (D5). A
// custom Bot adds the role the user wrote for it; the main Bot's role is Agent-facing
// text, so its caller passes none.
const BotConversationEmpty: React.FC<{ name: string; avatar: BotAvatarSpec | null; role: string }> = ({ name, avatar, role }) => {
  const { t } = useTranslation();
  return (
    <div className="flex flex-1 flex-col items-center justify-center gap-3 px-6 text-center">
      {/* The conversation's own face: the mascot stands on the page, without a well. */}
      <BotAvatar avatar={avatar} name={name} size={64} />
      <div className="max-w-[420px] text-[15px] font-semibold text-foreground">{t('bots.conversation.emptyTitle', { name })}</div>
      {role && <div className="max-w-[440px] text-[13px] leading-relaxed text-foreground/80">{role}</div>}
      <div className="max-w-[440px] text-balance text-[13px] leading-relaxed text-muted">{t('bots.conversation.emptyBody', { name })}</div>
    </div>
  );
};

interface ChatRoutePickerProps {
  session: WorkbenchSession;
  agents: VibeAgentBrief[];
  defaultAgentName: string | null;
  // Applies to the local row first, then persists — never awaited by the picker.
  onPatch: (changes: Partial<WorkbenchSession>) => void;
  /** A queued ``onPatch`` write is still in flight. */
  patchSaving?: boolean;
  working: boolean;
  /** A Bot's conversation: its Agent is internal to the Bot, so the picker shows
   *  and moves only the model, effort, and speed (docs/plans/bots.md D5); the
   *  server refuses any other route. */
  lockAgent?: boolean;
  /** True while this chat surface is visible and writable, so the switch-model
   *  shortcut can open the picker. */
  shortcutEnabled?: boolean;
  /** Return keyboard focus to the chat composer after closing the picker via keyboard. */
  onReturnFocus?: () => void;
}

// The live session's agent/model/effort picker, hosted by the composer's action
// row: the route is "who answers the next message", so it sits beside Send.
// Read-only sessions never mount it — their header names the frozen route.
const ChatRoutePicker: React.FC<ChatRoutePickerProps> = ({ session, agents, defaultAgentName, onPatch, patchSaving, working, lockAgent = false, shortcutEnabled = false, onReturnFocus }) => {
  const { t } = useTranslation();
  const api = useApi();
  const defaultAgent = defaultAgentName ? agents.find((agent) => agent.name === defaultAgentName) : null;
  // Mirrors update_session's guard. A session with a NATIVE conversation can
  // still move to another backend: the server replaces the conversation and
  // hands the next turn a handoff (docs/plans/2026-10-22-session-backend-switch.md).
  // It stays on its backend while a turn is RUNNING (the in-flight turn binds
  // its native on the current route any moment), as a pending fork, and for
  // good once it has a Vibey conversation: Vibey is where a session can move
  // to, never from. A bound session also has no "default" choice, which would
  // clear it to a blank backend. A locked session with a KNOWN backend keeps
  // the picker open for same-backend agent/model changes; locked with a BLANK
  // backend (the global-default route mid-turn) has no valid choice at all —
  // every concrete pick would 409 — so the picker disables until the turn
  // settles. Idle blank-backend rows with a native (legacy, pre-backfill) stay
  // enabled: the server allows their one-time "initial pin".
  const concreteBackend = session.agent_backend?.trim() || null;
  // A fast turn's response confirms or contradicts the fast tier on its hop, so
  // the picker reads that answer again when one ends: the mark follows what ran.
  const fastBackend = session.speed === 'fast' ? (concreteBackend ?? defaultAgent?.backend ?? null) : null;
  const wasWorkingRef = useRef(working);
  useEffect(() => {
    if (wasWorkingRef.current && !working && fastBackend) refreshFastModels(api, fastBackend);
    wasWorkingRef.current = working;
  }, [api, fastBackend, working]);
  const nativeBound = Boolean(session.native_session_id);
  const pendingForkBackend =
    !session.native_session_id &&
    session.metadata?.created_via === 'session_fork' &&
    typeof session.metadata?.fork_source_backend === 'string'
      ? session.metadata.fork_source_backend.trim() || null
      : null;
  const backendLocked =
    (nativeBound && concreteBackend === 'vibey') || working || Boolean(pendingForkBackend);
  const pinnedBackend = lockAgent
    ? concreteBackend
    : pendingForkBackend ?? (backendLocked ? concreteBackend : null);
  const canClearToDefault = !lockAgent && !backendLocked && !nativeBound;
  // A Bot's conversation shows only the model and effort: its Agent is the Bot's
  // own, read here only for its backend and default model.
  const pickableAgents = lockAgent ? agents.filter((agent) => agent.name === session.agent_name) : agents;
  const pickerDisabled = working && !concreteBackend && !pendingForkBackend;
  const defaultRoute = defaultAgent
    ? {
        agent_name: defaultAgent.name,
        agent_id: defaultAgent.id,
        agent_backend: defaultAgent.backend,
        agent_variant: defaultAgent.backend,
        model: defaultAgent.model,
        reasoning_effort: defaultAgent.reasoning_effort,
      }
    : undefined;
  const inheritsDefault = !session.agent_name && !session.agent_backend;
  return (
    <AgentRoutePicker
      presentation="compact"
      value={session}
      agents={pickableAgents}
      agentLocked={lockAgent}
      onChange={onPatch}
      saving={patchSaving}
      disabled={pickerDisabled}
      allowedBackends={pinnedBackend ? [pinnedBackend] : undefined}
      defaultLabel={
        canClearToDefault
          ? defaultAgent
            ? t('newSession.defaultAgentNamed', { name: agentDisplayLabel(defaultAgent, t('common.removedAssistant')) })
            : t('newSession.defaultAgent')
          : undefined
      }
      defaultRoute={defaultRoute}
      isDefaultRoute={inheritsDefault}
      triggerClassName="max-w-[min(60vw,360px)]"
      align="end"
      speed={session.speed ?? null}
      onSpeedChange={(speed) => {
        onPatch({ speed });
        // The latest choice is where the next new Session starts.
        void api.setFastModeDefault(speed === 'fast').catch(() => undefined);
      }}
      shortcutEnabled={shortcutEnabled}
      onReturnFocus={onReturnFocus}
    />
  );
};

interface ChatHeaderBarProps {
  session: WorkbenchSession;
  agents: VibeAgentBrief[];
  defaultAgentName: string | null;
  // Applies to the local row first, then persists — never awaited by the header.
  onPatch: (changes: Partial<WorkbenchSession>) => void;
  onBack: () => void;
  // The EFFECTIVE mode (ChatPage passes ``showPageActive``): whether the page is
  // actually framed right now, which a read-only session is never.
  showPageMode: boolean;
  showPageBusy: boolean;
  onToggleShowPage: () => void;
  onPrepareShowPageLaunch: (sessionId: string) => Promise<boolean>;
  onShowPageVisibilityChange?: (payload: ShowPageLinkInfo) => void;
  onShareOpenChange?: (open: boolean) => void;
  annotation: AnnotationBridge;
  onAnnotateOpenChange?: (open: boolean) => void;
  // Read-only session: the title and the agent route render as static text — the
  // server refuses both edits (409 archived / 403 reserved) — and the Show Page action
  // cluster is withdrawn entirely (see showPageControlActions). The REASON, not a
  // boolean, because it also picks the badge: a runtime-owned row is not "Archived".
  readOnlyReason: SessionReadOnlyReason | null;
  writable?: boolean;
  showPageAccess?: ShowPageAccess | null;
  canOpenShowPage?: boolean;
  canManageShowPage?: boolean;
  canReadShowPageDetail?: boolean;
  canManageInstance?: boolean;
  canPinToDock?: boolean;
  // Shared session actions, rendered behind a ⋯ beside the title on desktop and
  // at the far right of the compact mobile bar. Empty (or absent) withdraws the
  // trigger — which is what a read-only session yields, since every one of those
  // writes is refused.
  sessionActions?: SessionActionDescriptor[];
  /** Open the in-conversation Find bar (avibe-bot/avibe#4238). */
  onOpenFind?: () => void;
  /** Open the reset-conversation confirmation for a Bot's permanent Session. */
  onResetConversation?: () => void;
  // Lets the menu's Rename row focus the title field that already lives here.
  titleFieldRef?: React.Ref<TitleFieldHandle>;
}

// Exported for the read-only regression test (ChatArchivedReadOnly.test.tsx),
// which renders the header alone rather than mounting the whole page.
export const ChatHeaderBar: React.FC<ChatHeaderBarProps> = ({ session, agents, defaultAgentName, onPatch, onBack, showPageMode, showPageBusy, onToggleShowPage, onPrepareShowPageLaunch, onShowPageVisibilityChange, onShareOpenChange, annotation, onAnnotateOpenChange, readOnlyReason, writable = readOnlyReason === null, showPageAccess = null, canOpenShowPage = true, canManageShowPage = true, canReadShowPageDetail = writable, canManageInstance = false, canPinToDock = false, sessionActions, onOpenFind, onResetConversation, titleFieldRef }) => {
  const { t } = useTranslation();
  // A Bot's conversation (docs/plans/bots.md D5) shows the Bot — avatar and display
  // name, on a phone also the switch to the other Bots (BotConversationTitle) — in
  // place of the editable title, with its profile and "Hide details" in the ⋯ menu.
  // Its id says it is a Bot's before the Bot list answers; until then the title stays static.
  const { botForSession, canManage: canManageBots, openProfile: openBotProfile, setHideDetails } = useBots();
  const { showToast } = useToast();
  const conversationBot = botForSession(session.id);
  const botConversation = isBotSessionId(session.id);
  const isBotTarget = Boolean(
    conversationBot
    || (botConversation
      && !session.project_id
      && (session.metadata?.kind === 'bot' || session.metadata?.kind === 'main')),
  );
  const windowChrome = useDesktopWindowChrome();
  const readOnly = !writable;
  const sessionReadOnly = readOnlyReason !== null;
  const showPageActions = showPageControlActions(sessionReadOnly, showPageMode);
  const showLaunchControl = showPageActions.visualize && (showPageMode || canOpenShowPage);
  // Share lives ONLY while the page is framed (owner ruling 2026-08-17): the
  // chat header never carries it, for anyone — access-only managers reach it
  // from the framed view (or the app window title bar) instead.
  const showShareControl = showPageActions.share && canManageShowPage;
  // ``!readOnly`` twice over: useSessionActions already yields an empty list for a
  // read-only session, and the withdrawal is re-stated here so this header cannot
  // grow a ⋯ full of guaranteed-409 rows if a future caller passes actions anyway.
  const botActions: SessionActionDescriptor[] = conversationBot && writable && canManageBots
    ? [
        {
          id: 'profile',
          group: 'organize',
          icon: Pencil,
          label: t('bots.conversation.editProfile'),
          onSelect: () => openBotProfile({ kind: 'edit', handle: conversationBot.handle }),
        },
        {
          id: 'details',
          group: 'organize',
          icon: EyeOff,
          label: t('bots.conversation.hideDetails'),
          checked: conversationBot.hide_details,
          onSelect: () => {
            void setHideDetails(conversationBot.handle, !conversationBot.hide_details).then((saved) => {
              if (!saved) showToast(t('bots.conversation.hideDetailsFailed'), 'error');
            });
          },
        },
        ...(onResetConversation
          ? [
              {
                id: 'reset' as const,
                group: 'lifecycle' as const,
                icon: MessageSquarePlus,
                label: t('bots.conversation.reset'),
                danger: true,
                onSelect: onResetConversation,
              },
            ]
          : []),
      ]
    : [];
  const findActions: SessionActionDescriptor[] = onOpenFind && !showPageMode
    ? [
        {
          id: 'find',
          group: 'find',
          icon: Search,
          label: t('chat.find.menuAction'),
          hint: findInChatShortcutLabel(),
          onSelect: onOpenFind,
        },
      ]
    : [];
  const writableHeaderActions = writable ? [...botActions, ...(sessionActions ?? [])] : [];
  const headerSessionActions = [...findActions, ...writableHeaderActions];
  const hasSessionActions = headerSessionActions.length > 0;
  // Compact also serves narrow desktop windows, which keep their session menu.
  const mobileDevice = isNativeShell() || isIosDevice()
    || (typeof navigator !== 'undefined' && /Android/i.test(navigator.userAgent));
  const showCompactSessionActions = hasSessionActions && !(mobileDevice && showPageMode);
  const defaultAgent = defaultAgentName ? agents.find((agent) => agent.name === defaultAgentName) : null;
  const sessionAgentLabel = sessionAgentDisplayName(session, agents, t('common.removedAssistant'));
  const header = (
    // A single compact row (ui/design: chat/header/title-hover): back button + click-to-edit
    // title and the session menu on the left, page controls on the right. The
    // live agent/model/effort picker sits in the composer's action row (see
    // ChatRoutePicker); a read-only session names its frozen route here. The bar
    // runs edge-to-edge (the page root cancels the shell padding) with a
    // hairline bottom border separating it from the scrolling transcript.
    // No project-id pill and no override banner — both were noise the user
    // flagged (regression feedback #1/#3).
    <div data-chat-header="" data-tauri-drag-region={desktopDragRegion()} className={clsx(
      'h-[calc(2.75rem+env(safe-area-inset-top))] shrink-0 border-b border-border bg-background/92 px-4 pt-[env(safe-area-inset-top)] backdrop-blur',
      'md:h-auto md:bg-surface/70 md:px-8 md:py-2.5 md:pt-2.5',
      windowChrome && 'md:h-full',
    )}>
      <div data-tauri-drag-region={desktopDragRegion()} className={clsx(
        'mx-auto flex h-full w-full max-w-[1080px] items-center gap-3 md:h-auto',
        windowChrome && 'md:h-full',
      )}>
        <Button
          type="button"
          variant="outline"
          size="icon"
          onClick={onBack}
          aria-label={t('chat.back')}
          className="size-7 shrink-0"
        >
          <ArrowLeft className="size-3.5" />
        </Button>
        {conversationBot ? (
          <BotConversationTitle bot={conversationBot} />
        ) : (
          <TitleField
            key={session.id}
            ref={titleFieldRef}
            title={session.title}
            onCommit={(title) => onPatch({ title })}
            readOnly={readOnly || botConversation}
          />
        )}
        {/* Desktop: the session menu belongs to the session's name, so it sits
            right after the title rather than among the page-level controls on
            the right. Mobile keeps its own trigger at the far right below. */}
        {hasSessionActions && (
          <ChatSessionActionMenu
            actions={headerSessionActions}
            label={t('workbench.sessionActions')}
            viewport="wide"
          />
        )}
        {/* Hidden while the Show Page is open so the view gets the full width.
            On a read-only session the route is frozen, so show it as static text
            plus a badge naming WHY; a live session picks its route in the
            composer instead. A runtime-owned
            row has no backend at all (``agent_backend`` is empty by design), so the
            agent name — which would fall back to the default agent's, naming a route
            this session will never run — is omitted there rather than invented. */}
        {!showPageMode && readOnly && (!isBotTarget || readOnlyReason !== null) && (
          <div className="flex min-w-0 shrink-0 items-center gap-1.5">
            {readOnlyReason !== 'system' && !isBotTarget && (
              <span className="truncate text-[12px] font-medium text-muted">
                {sessionAgentLabel || (defaultAgent ? agentDisplayLabel(defaultAgent, t('common.removedAssistant')) : t('newSession.defaultAgent'))}
              </span>
            )}
            {readOnlyReason && (
              <Badge variant="secondary" className="shrink-0 px-1.5 py-0 text-[10px] font-bold">
                {readOnlyReason === 'system' ? t('common.systemSession') : t('common.archived')}
              </Badge>
            )}
          </div>
        )}
        {/* Chat hides the brand header, so mount the install nudge here too —
            IM-launched users often land straight in a chat. Renders only on iOS
            Safari + not-installed; null otherwise. Hidden below `sm` (640px) so
            phone-width headers keep the avatar, name, chevron/count, and page
            controls (the Share panel carries the Safari Add-to-Home-Screen
            instruction); `sm:contents` restores the flex item at wider widths
            with zero gap when InstallHint returns null (ui/design:
            chat/header/phone-safari-show-page). */}
        <div className="hidden sm:contents">
          <InstallHint />
        </div>
        {/* Right-aligned actions. The Show Page toggle swaps the chat surface for
            this session's Show Page (the header bar stays); first open initializes
            the page + prompts the agent. It shows its label on desktop and stays
            icon-only on mobile. In Show Page mode a Share control sits beside the
            back-to-chat button. */}
        {/* In Show Page mode the order is: annotation control, launch/back, Share.
            Share exists only there — never on the plain chat header. */}
        {(showLaunchControl || showShareControl || showCompactSessionActions) && (
          <div className="ml-auto flex items-center gap-1.5">
            {showPageActions.annotate && writable && (
              <ShowPageAnnotateControl
                state={annotation.state}
                onEnable={annotation.enable}
                onDisable={annotation.disable}
                onSetMode={annotation.setMode}
                onPopoverOpenChange={onAnnotateOpenChange}
              />
            )}
            {showLaunchControl && (
              <ShowPageLaunchControl
                sessionId={session.id}
                title={session.title}
                showPageMode={showPageMode}
                busy={showPageBusy}
                onToggle={onToggleShowPage}
                onPrepareLaunch={onPrepareShowPageLaunch}
              />
            )}
            {showShareControl && (
              <ShowPageShareControl
                key={session.id}
                sessionId={session.id}
                showRoute={showPagePrivatePath(session.id)}
                initialAccess={showPageAccess}
                canReadDetail={canReadShowPageDetail}
                canManageInstance={canManageInstance}
                canPinToDock={canPinToDock}
                onPayloadChange={onShowPageVisibilityChange}
                onOpenChange={onShareOpenChange}
              />
            )}
            {showCompactSessionActions && (
              <ChatSessionActionMenu
                actions={headerSessionActions}
                label={t('workbench.sessionActions')}
                viewport="compact"
              />
            )}
          </div>
        )}
      </div>
    </div>
  );
  return windowChrome ? createPortal(header, windowChrome) : header;
};

interface TitleFieldProps {
  title: string | null;
  onCommit: (next: string | null) => void;
  // Archived session: render the title as plain text, with no edit affordance.
  readOnly?: boolean;
}

const TitleField = forwardRef<TitleFieldHandle, TitleFieldProps>(({ title, onCommit, readOnly }, ref) => {
  const { t } = useTranslation();
  const [editing, setEditing] = useState(false);
  const [value, setValue] = useState(title ?? '');
  const inputRef = useRef<HTMLInputElement | null>(null);

  useEffect(() => {
    setValue(title ?? '');
  }, [title]);

  useEffect(() => {
    if (editing) inputRef.current?.focus();
  }, [editing]);

  // The ⋯ menu's Rename row drives the header title the user already sees
  // instead of opening a second dialog for the same field. Inert while
  // read-only, where the title is static text with no input to focus.
  useImperativeHandle(
    ref,
    () => ({
      startEditing: () => {
        if (readOnly) return;
        setEditing(true);
        inputRef.current?.focus();
      },
    }),
    [readOnly],
  );

  if (readOnly) {
    return (
      <span className="min-w-0 flex-1 truncate text-[16px] font-bold text-foreground">
        {title || t('chat.untitled')}
      </span>
    );
  }

  if (!editing) {
    // A hover surface, not a trailing pencil, says "click to rename": the session
    // menu sits right after the title, and a hidden pencil would hold a blank gap
    // between the two.
    return (
      <button
        type="button"
        onClick={() => setEditing(true)}
        className="-mx-1.5 inline-flex min-w-0 items-center truncate rounded-md px-1.5 py-0.5 text-left text-[16px] font-bold text-foreground transition-colors hover:bg-wash"
      >
        <span className="truncate">{title || t('chat.untitled')}</span>
      </button>
    );
  }

  const commit = (next: string) => {
    const trimmed = next.trim();
    if (trimmed === (title ?? '')) {
      setEditing(false);
      return;
    }
    onCommit(trimmed || null);
    setEditing(false);
  };

  return (
    <Input
      ref={inputRef}
      value={value}
      onChange={(e) => setValue(e.target.value)}
      onBlur={() => commit(value)}
      onKeyDown={(e) => {
        if (e.key === 'Enter') commit(value);
        if (e.key === 'Escape') {
          setValue(title ?? '');
          setEditing(false);
        }
      }}
      placeholder={t('chat.titlePlaceholder')}
      className="h-8 flex-1 px-2 text-[15px] font-bold"
    />
  );
});
TitleField.displayName = 'TitleField';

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
  onQuickReply: (messageId: string, choice: string) => boolean | void | Promise<boolean | void>;
  onFailureRetry?: (messageId: string, options?: FailureRetryOptions) => Promise<boolean>;
  onResetConversation?: () => void;
  provisionRequestsByMessage: Map<string, VaultRequest[]>;
  onVaultRequestResolved: () => void;
  // Chat-selection toolbar: quote the selection into the composer, or fork +
  // ask in a new session seeded with the quote.
  onQuoteSelection: (text: string) => void;
  onAskInNewSession: (text: string) => void;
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
  // Rows the reader sent that the server has not answered yet (usePendingSends):
  // drawn as sending. ``sentRowFollow`` changes on each send, and brings the
  // bottom of the transcript, where the sent row is, into view.
  pendingIds?: ReadonlySet<string>;
  sentRowFollow?: number;
  // Whether a message came in live (the stream delivered it, or the reader sent
  // it here): only such rows enter with motion (lib/transcriptMotion). Without
  // it, every row new to the transcript counts as live.
  isLiveMessage?: (id: string) => boolean;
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
  needsLatestReload,
  onReloadLatest,
  onJumpToLatest,
  jumpTarget,
  onJumpHandled,
  highlightedId,
  messageFontSize,
  onQuickReply,
  onFailureRetry,
  onResetConversation,
  provisionRequestsByMessage,
  onVaultRequestResolved,
  onQuoteSelection,
  onAskInNewSession,
  readOnly,
  showHarnessMessages = true,
  followingTailRef,
  pendingIds = NO_PENDING_ROWS,
  sentRowFollow = 0,
  isLiveMessage = EVERY_ROW_LIVE,
  skeleton = false,
  activity,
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
}: TranscriptProps) {
  const { t, i18n } = useTranslation();
  const { instanceKind } = useInstanceAuthorization();
  const recovery = useModelHubRecovery(modelRecovery, working);
  // A Bot's empty conversation shows who it is (docs/plans/bots.md D5).
  const { botForSession, displayName: botDisplayName } = useBots();
  const conversationBot = botForSession(session.id);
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
  const latestRetryBoundary = useMemo(
    () => messages.reduce((last, message, index) =>
      message.type === 'user' || message.type === 'harness' || isRetryableFailureNotice(message)
        ? index : last, -1),
    [messages],
  );
  const latestResetFailureIndex = useMemo(() => latestResettableFailureIndex(messages), [messages]);
  const replyBotName = conversationBot ? botDisplayName(conversationBot) : null;
  const replyBotAvatar = conversationBot?.avatar ?? null;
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
  // own and is fresh in the commit that changes either side of the comparison.
  const [historyOverflows, setHistoryOverflows] = useState(false);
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
    (next: boolean) => {
      pinnedRef.current = next;
    },
    [pinnedRef],
  );
  // The conversation's motion (docs/plans/web-ui-motion.md M1–M4): it reads
  // where the conversation was on screen before a commit (BeforeCommit,
  // rendered below), and moves what the commit brought in or took away after the
  // restore, without touching either.
  const motion = useTranscriptMotion({ scrollRef, columnRef: contentRef, pinnedRef, sessionId: session.id });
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
          onResetConversation={
            onResetConversation && index === latestResetFailureIndex ? onResetConversation : undefined
          }
          retryDisabled={isNotifyMessageType(message.type) && (working || index < latestRetryBoundary)}
          vaultRequests={provisionRequestsByMessage.get(message.id)}
          onVaultRequestResolved={onVaultRequestResolved}
          onOpenLocalFile={openLocalFile}
          readOnly={readOnly}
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
          pending={pendingIds.has(message.id)}
          enterClassName={rowHandover}
          onDepart={motion.depart}
          offloadedHeight={rowOffloadedHeight}
        />
        {after?.map((group) => renderActivityChip(group))}
      </>
    );
  };
  // With Harness rows hidden, a conversation that holds nothing else reads as new.
  const empty = !skeleton && (showHarnessMessages ? messages.length === 0 : transcriptItems.length === 0 && !hasOlder) && !working;
  // Rows that replace the skeleton fade in where it was (ui/design: system/skeleton).
  const rowHandover = useSkeletonHandover(skeleton);
  // The end-of-history line answers "why did paging stop?" — a question only a
  // reader who actually scrolled can have asked. A chat that fits the viewport
  // never paged, so there the same line is noise rather than an answer.
  const atHistoryStart = !hasOlder && historyOverflows;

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
    // away from the bottom means the reader has already left the tail.
    if (pinnedRef.current
      && drop > 0.5
      && !isShrinkClamp(drop, bottomGap)
      && bottomGap > 1
      && !bottomBounceRef.current
      && !takebackRef.current) {
      setFollowingTail(false);
      captureAnchor();
    }
    if (pinnedRef.current) {
      if (bottomGap > (fromScroll ? 1 : 0.5)) {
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
                now.scrollTop = now.scrollHeight;
                lastWriteAtRef.current = performance.now();
                pendingWriteScrollEndRef.current = true;
              }
              lastScrollTopRef.current = Math.max(0, now.scrollTop);
            });
          }
        } else {
          el.scrollTop = el.scrollHeight;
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
      const applied = el.scrollTop - before;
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
            rowTop: target.rowTop === undefined ? undefined : target.rowTop + delta,
          };
        } else {
          captureAnchor();
        }
      } else {
        anchorRef.current = {
          ...target,
          top: target.top + applied,
          rowTop: target.rowTop === undefined ? undefined : target.rowTop + applied,
        };
      }
    }
    // A programmatic adjustment must not look like upward input when its
    // queued scroll event is delivered.
    lastScrollTopRef.current = Math.max(0, el.scrollTop);
  }, [captureAnchor, isAtRest, isShrinkClamp, jumpTarget, pinnedRef, setFollowingTail, whenSettled]);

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

  const scrollToBottom = useCallback(() => {
    const el = scrollRef.current;
    if (!el) return;
    if (el.scrollHeight - el.clientHeight - el.scrollTop > 0.5) {
      el.scrollTop = el.scrollHeight;
      lastWriteAtRef.current = performance.now();
      pendingWriteScrollEndRef.current = true;
    }
    lastScrollTopRef.current = Math.max(0, el.scrollTop);
    takebackRef.current = null;
    setFollowingTail(true);
    anchorRef.current = null;
    setShowJump(false);
  }, [setFollowingTail]);

  // The reader sent a message: it is the last row, so follow the tail to it,
  // also from a scrolled-up position, the way a sent message lands in any chat.
  useEffect(() => {
    if (!sentRowFollow) return undefined;
    stopGlideToLatest();
    const id = requestAnimationFrame(() => scrollToBottom());
    return () => cancelAnimationFrame(id);
  }, [sentRowFollow, scrollToBottom, stopGlideToLatest]);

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
      scrollToBottom();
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
        scrollToBottom();
        return;
      }
      setFollowingTail(false);
      anchorRef.current = null;
      if (distance > far) {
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
        scrollToBottom();
      };
      glide.frame = requestAnimationFrame(step);
    };
    if (isAtRest()) run();
    else void whenSettled().then(run);
  }, [isAtRest, scrollToBottom, setFollowingTail, stopGlideToLatest, whenSettled]);

  const jumpToLatest = useCallback(() => {
    onJumpToLatest?.();
    if (!needsLatestReload) {
      glideToLatest();
      return;
    }
    void reloadLatestRef.current().then((installed) => {
      if (installed) requestAnimationFrame(() => glideToLatest());
    });
  }, [needsLatestReload, glideToLatest, onJumpToLatest]);
  useEffect(() => stopGlideToLatest, [stopGlideToLatest]);

  // The one path that starts an older-page load, so upward input and the
  // retry affordance cannot drift apart on how a failure is recorded.
  // Fingers on the screen, counted over the whole document: a finger that went
  // down on the transcript can still be on the screen after one lifted
  // elsewhere, and a touch that ends outside it never reaches its handlers.
  useEffect(() => {
    const count = (event: TouchEvent) => {
      touchesRef.current = event.touches.length;
      // A finger on the screen takes over from any rubber band, and from the
      // glide to the latest message.
      if (event.type === 'touchstart') {
        bottomBounceRef.current = false;
        lastInputAtRef.current = performance.now();
        stopGlideToLatest();
      }
    };
    const types = ['touchstart', 'touchend', 'touchcancel'] as const;
    for (const type of types) document.addEventListener(type, count, { capture: true, passive: true });
    return () => {
      for (const type of types) document.removeEventListener(type, count, { capture: true });
    };
  }, [stopGlideToLatest]);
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
    setFollowingTail(false);
    captureAnchor();
    setOlderLoadFailed(false);
    void Promise.resolve(loadOlderRef.current(whenSettled)).then((ok) => {
      if (lastSessionRef.current !== requestingSession) return;
      loadInFlightRef.current = false;
      const el = scrollRef.current;
      if (ok === false && el && el.scrollTop <= olderPrefetchBand(el)) setOlderLoadFailed(true);
    });
  }, [captureAnchor, hasOlder, jumpTarget, loadingOlder, pinnedRef, restoreScrollPosition, session.id, setFollowingTail, whenSettled]);

  // Only upward input asks for another page. Settling a request or changing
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
      restoreScrollPosition({ fromScroll: true });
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
        el.scrollTop = takeback.to;
        lastWriteAtRef.current = now;
        pendingWriteScrollEndRef.current = true;
        lastScrollTopRef.current = Math.max(0, el.scrollTop);
        return;
      }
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
    setFollowingTail(pinned);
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
    setFollowingTail(false);
    captureAnchor();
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
      setFollowingTail(false);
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
      setFollowingTail(true);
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
    stopGlideToLatest();
    setFollowingTail(true);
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
    const el = scrollRef.current;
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
  }, [session.id, jumpTarget, pinnedRef, scrollToBottom, setFollowingTail, stopGlideToLatest]);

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
      setFollowingTail(false);
      const row = el.querySelector(`[data-message-id="${CSS.escape(jumpTarget)}"]`);
      if (row) {
        row.scrollIntoView({ block: 'center' });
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
    onJumpToUnread?.();
  }, [onJumpToUnread]);

  // Scroll the frozen unread divider to the top of the transcript viewport (~16px
  // breathing room) when the user taps the top-right unread jump chip.
  useEffect(() => {
    if (!unreadJumpTarget) return;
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
      setFollowingTail(false);
      const target = el.querySelector<HTMLElement>('[data-unread-divider]')
        ?? el.querySelector<HTMLElement>(`[data-message-id="${CSS.escape(unreadJumpTarget)}"]`);
      if (target) {
        const sRect = el.getBoundingClientRect();
        const dRect = target.getBoundingClientRect();
        const nextTop = Math.max(0, el.scrollTop + (dRect.top - sRect.top) - 16);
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
        setFollowingTail(false);
        target.scrollIntoView({ block: 'center' });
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
      el.scrollTop += offset;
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
      recovery.active,
      recovery.label,
      sentRowFollow,
      needsLatestReload,
      isForkedSession,
      forkSourceSessionId,
      forkSourceSessionTitle,
      hasResetConversation,
      hasFailureRetry,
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
    afterCommit(isLiveMessage, motionStill);
  }, [contentCommitToken, afterCommit, isLiveMessage, motionStill]);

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
      setHistoryOverflows(el.scrollHeight > el.clientHeight + 1);
      restoreScrollPosition();
      evaluateUnreadChip();
    });
    ro.observe(content);
    // The viewport shrinking under the reader is a resize too: pin-to-bottom has to
    // re-pin and the anchor has to hold, exactly as when the content itself grew.
    ro.observe(el);
    return () => ro.disconnect();
  }, [empty, evaluateUnreadChip, restoreScrollPosition]);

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
      {!readOnly && (
        <SelectionQuoteToolbar
          containerRef={scrollRef}
          // Both write actions are omitted rather than offered just to fail —
          // see transcriptSelectionActions. Copy (and Select all, inside a bubble) stay.
          onQuote={selectionActions.quote ? onQuoteSelection : undefined}
          // Forking needs a bound native session (mirrors the sidebar's fork gate).
          onAskInNew={selectionActions.askInNew ? onAskInNewSession : undefined}
        />
      )}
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
        onPointerDown={() => {
          lastInputAtRef.current = performance.now();
          stopGlideToLatest();
          pagingGestureRef.current = { kind: 'pointer', consumed: false, at: 0 };
        }}
        onWheel={(event) => {
          lastInputAtRef.current = performance.now();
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

/**
 * A Harness group in the transcript: its head, and while it is open its members on the rail and the bar
 * that closes it, each a transcript item of its own. Closed, the members fold back while the head still
 * draws as open, then the layout lets go of them in one commit (lib/motion useDisclosure).
 */
function HarnessGroupItem({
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

const ForkSourceBanner: React.FC<{ sourceSessionId: string; sourceTitle: string | null }> = ({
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
  onQuickReply?: (messageId: string, choice: string) => boolean | void | Promise<boolean | void>;
  onFailureRetry?: (messageId: string, options?: FailureRetryOptions) => Promise<boolean>;
  onResetConversation?: () => void;
  retryDisabled?: boolean;
  vaultRequests?: VaultRequest[];
  onVaultRequestResolved?: () => void;
  onOpenLocalFile?: (target: LocalFileLinkTarget) => void | Promise<void>;
  // Archived session: the row still renders in full — including the quick-reply
  // group and which option was chosen, which is part of the transcript — but the
  // group is frozen, so an old quick reply can no longer POST a doomed message.
  readOnly?: boolean;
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
  // How the row enters: the handover fade when it replaces a skeleton.
  enterClassName?: string;
  // Told as a sending row goes without the server's row taking its place (the
  // send failed), while it is still on screen, so it can sink back the way it came.
  onDepart?: (node: HTMLElement, kind: DepartureKind) => void;
  /** Exact previously measured height (px) while this far-off-screen settled row's
   *  inner body is offloaded; null/undefined renders the full row body. */
  offloadedHeight?: number | null;
};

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
      <div data-message-id={message.id} className={rowClass('justify-start')}>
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
  onResetConversation,
  retryDisabled,
  vaultRequests,
  onVaultRequestResolved,
  onOpenLocalFile,
  readOnly,
  highlighted,
  findQuery,
  findActiveOccurrence = null,
  harnessOpen = false,
  onHarnessOpenChange,
  pending = false,
  enterClassName,
  omitOuterWrapper,
}: MessageRowProps & { omitOuterWrapper: boolean }) {
  const { t } = useTranslation();
  const navigate = useNavigate();
  // Read here rather than threaded down as a prop: context reaches through the
  // row's memo, so a personal↔organization change repaints the transcript
  // without the page having to re-create every row's props.
  const { instanceKind } = useInstanceAuthorization();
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
  const isHarness = row.kind === 'harness';
  const isUser = row.kind === 'user';
  const isVaultNotification = isNotify && isVaultCallback(message);
  // Trigger-message provenance click-through (contract A9a/A9b): agent-callback
  // rows link to the source session's chat; task/watch rows to the Harness view.
  const triggerLink = isHarness ? chatTriggerLink(message, t('chat.source.agentFallback')) : null;
  const turnCarryKey = isHarness ? turnCarryLabelKey(message) : null;
  const vaultStatusKey = isVaultCallback(message) ? vaultCallbackStatusKey(message) : null;
  const messageFontStyle = { fontSize: `${normalizeChatMessageFontSize(messageFontSize)}px` };
  const resultPresentation = useMemo(() => resultFooterParts(message), [message]);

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
  const messageAttachments = readMessageAttachments(message.content);
  const attachmentsNode = messageAttachments.length > 0 ? (
    <div className="mt-2 flex flex-col gap-2">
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

  // Agent quick-reply buttons: the options AND the chosen answer both live on
  // THIS message's ``content`` (parsed server-side; the chosen answer recorded on
  // the same message is the single source of truth for the lock — no correlating
  // a separate user reply). IM channels render native buttons from the same parse.
  const qr = agentAuthored
    ? (message.content as { quick_replies?: unknown; quick_reply_chosen?: unknown } | null)
    : null;
  const quickReplyOptions = Array.isArray(qr?.quick_replies)
    ? qr!.quick_replies.filter((x): x is string => typeof x === 'string' && x.length > 0)
    : [];
  const quickReplyChosen = typeof qr?.quick_reply_chosen === 'string' ? qr.quick_reply_chosen : null;
  const quickRepliesNode =
    quickReplyOptions.length > 0 && onQuickReply ? (
      <QuickReplies
        options={quickReplyOptions}
        chosen={quickReplyChosen}
        // Archived: keep the record (which options were offered, which was
        // chosen) but lock the group so no click can start a rejected send.
        readOnly={readOnly}
        onChoose={(choice) => onQuickReply(message.id, choice)}
      />
    ) : null;
  // Unlike a `$<NAME>` marker in the reply text, attached requests are live
  // pending state, not authored transcript content. Archive expires that state,
  // so a stale tab must withdraw the card instead of preserving a false action.
  const vaultRequestsNode = !readOnly && vaultRequests?.length && onVaultRequestResolved ? (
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
  const bodyNode = resultPresentation.body ? (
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
      className="inline-flex max-w-full flex-wrap items-center gap-x-1.5 gap-y-0.5 px-1 font-mono text-[10px] text-muted opacity-0 group-hover/message:opacity-100 group-focus-within/message:opacity-100 pointer-coarse:opacity-100"
    >
      <span className="whitespace-nowrap">{formatLocalDateTime(message.created_at)}</span>
      {resultPresentation.footer ? <span className="min-w-0 break-words">{resultPresentation.footer}</span> : null}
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

  // ----- Notify: compact gold pill, left-aligned (a status marker) -----
  if (isNotify) {
    // A notice in the workspace thread reports on another Session (ui/design: chat/workspace-notices/*).
    const failureSource = workspaceNoticeSource(message);
    return (
      <div data-message-id={message.id} className={rowClass('justify-start')}>
        <div className="group/message flex max-w-[min(92%,860px)] flex-col items-start gap-1">
          <div className="inline-flex w-fit max-w-full items-start gap-1.5 rounded-2xl rounded-tl-md border border-gold/30 bg-gold/[0.08] px-3 py-1.5 text-[12px] text-gold-ink">
            <Bell className="mt-px size-3 shrink-0" />
            <span className="flex min-w-0 flex-col">
              <span className="min-w-0 break-words">
                <span className="font-semibold">{t(isVaultNotification ? 'chat.source.vault' : 'chat.notifyLabel')}</span>
                {vaultStatusKey && (
                  <span className="font-normal text-gold-ink/80"> · {t(vaultStatusKey)}</span>
                )}
                {resultPresentation.body && (
                  <span className="font-normal text-gold-ink/80">
                    {' · '}
                    {findQuery
                      ? splitTextForFind(resultPresentation.body, findQuery, findActiveOccurrence).map((part, idx) =>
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
                      : resultPresentation.body}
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
          <div className="flex flex-wrap items-center gap-1.5 empty:hidden">
            <FailureNextStep
              message={message}
              readOnly={readOnly}
              disabled={retryDisabled}
              onRetry={onFailureRetry}
            />
            {onFailureRetry && !offersContinueOnVibey(message) && (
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
      <div className="group/message flex max-w-[min(92%,860px)] flex-col items-end gap-1">
        {senderHead}
        <div
          className={clsx(USER_BUBBLE, 'transition-opacity duration-200', pending && 'opacity-60')}
          style={messageFontStyle}
        >
          {bodyNode}
          {attachmentsNode}
        </div>
        {/* A spoken message says so under its bubble (ui/design: mobile/main-bot-voice/i-conversation). */}
        {isVoiceMessage(message.metadata) ? (
          <div className="flex items-center gap-1.5">
            {senderHead ? null : time}
            <VoiceMark />
          </div>
        ) : senderHead ? null : time}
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
                  {t(harnessChipLabelKey(message))}
                  <ArrowUpRight className="size-3 shrink-0" />
                </button>
              ) : (
                <span className="shrink-0 text-[11px] font-medium text-cyan-ink">
                  {t(harnessChipLabelKey(message))}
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
  // Temporary RC indicator: small plain muted tag beside the Bot name above the
  // bubble for stored mid-Turn reply tool results (metadata.output_id starting "reply:").
  const showMidTurnReplyTag = isAgent && isMidTurnReplyMessage(message);
  const agentInner = (
    <div className="group/message flex max-w-[min(92%,860px)] flex-col items-start gap-1">
      {/* The working bubble draws the same head: a reply that takes its place keeps it still. */}
      <div {...{ [HEAD_ATTRIBUTE]: '' }} className="flex items-center gap-2 px-0.5">
        {agentIdentity && replyBotName ? (
          <BotAvatar avatar={replyBotAvatar} name={replyBotName} size={24} />
        ) : (
          <RoleAvatar tone={isAgent ? 'mint' : 'muted'}>{agentIdentity ? <BackendAvatar backend={agentBackend ?? sessionAgentBackend ?? ''} /> : <Info />}</RoleAvatar>
        )}
        {name && <span className="text-[11px] font-medium text-muted">{name}</span>}
        {showMidTurnReplyTag && (
          <span
            data-mid-turn-reply-tag=""
            className="rounded border border-border/80 bg-foreground/[0.03] px-1.5 py-px text-[10px] leading-tight text-muted"
          >
            {t('chat.midTurnReplyTag')}
          </span>
        )}
      </div>
      {bodyNode || attachmentsNode ? (
        <div className={isAgent ? AGENT_BUBBLE : SYSTEM_BUBBLE} style={messageFontStyle}>
          {bodyNode}
          {attachmentsNode}
        </div>
      ) : null}
      {quickRepliesNode}
      {vaultRequestsNode}
      {time}
    </div>
  );
  if (omitOuterWrapper) return agentInner;
  return (
    <div data-message-id={message.id} className={rowClass('justify-start')}>
      {agentInner}
    </div>
  );
});

const ChatMissing: React.FC<{ onBack: () => void }> = ({ onBack }) => {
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
