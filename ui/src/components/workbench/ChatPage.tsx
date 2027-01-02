import { useLiveActivityObservation } from '../../lib/useLiveActivityObservation';
import { useWindowManager } from '../../context/WindowManagerContext';
import { useDesktopWindowChrome } from '../../context/DesktopWindowChromeContext';
import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState, useSyncExternalStore } from 'react';
import { flushSync } from 'react-dom';
import { useTranslation } from 'react-i18next';
import { Link, Navigate, useLocation, useNavigate, useParams, useSearchParams } from 'react-router-dom';
import { ArrowLeft, UploadCloud, X } from 'lucide-react';
import clsx from 'clsx';
import { useApi } from '../../context/ApiContext';
import { isBareCode, parseServerLocalizedRejection, selectApiErrorFields } from '../../context/apiErrorParse';
import { useToast } from '../../context/ToastContext';
import { useWorkbenchInbox } from '../../context/WorkbenchInboxContext';
import { useWorkbenchProjectsSnapshotGetter } from '../../context/WorkbenchProjectsContext';
import { useInstanceAuthorization } from '../../context/InstanceAuthorizationContext';
import { useBots } from '../../context/BotsContext';
import { botSessionIdForHandle, conversationDetails, isBotSessionId, isSelectableAgent, liveBotAgentNames, type Bot } from '../../lib/bots';
import type { VoiceTarget } from '../voice/VoiceCard';
import { useRegisterComposerTarget, type ComposeTarget, type ComposerInsertTarget } from '../../context/ComposerBridgeContext';
import { BrowserHandovers } from './BrowserHandovers';
import { composeReady } from './composeReady';
import type { MessageQuote, SessionRuntimeState, VaultRequest, VibeAgentBrief, WorkbenchMessage, WorkbenchSession } from '../../context/ApiContext';
import { hasNativeCapability, nativeDirectPageHidden } from '../../lib/native';
import { apiFetch } from '../../lib/apiFetch';
import { readChatViewMode, writeChatViewMode } from '../../lib/chatViewMemory';
import { normalizeChatMessageFontSize } from '../../lib/chatDisplay';
import { setConfigField } from '../../lib/configMutations';
import { isAgentActivityBoundaryMessage, isDetailMessage, isTerminalAgentMessage, isTranscriptMessage, shouldRefreshAgentActivityForMessage } from '../../lib/chatMessageTypes';
import { chatRowKind } from '../../lib/chatRowKind';
import { useIosKeyboardInset } from '../../lib/useIosKeyboardInset';
import { dismissSoftKeyboard } from '../../lib/softKeyboard';
import { isProxyMediaUrl } from '../../lib/mediaProxy';
import { readMessageAttachments } from '../../lib/messageAttachments';
import { isVaultApprovalRequest, placeVaultProvisionRequests } from '../../lib/vaultRequestPlacement';
import { editorPath, type ShowPageLinkInfo } from '../../lib/showPageLinks';
import { showPageHeaderAccess, showPageRestoreAccessDecision, type ShowPageAccessProbe } from '../../lib/showPageAccess';
import { showPageEmbeddedPath, showPagePrivatePath } from '../../apps/showPageAvatar';
import { canMarkConversationRead, usePageActive, usePagePresented } from '../../lib/pageActivity';
import { chatOpened, isWindowInUse, onSignOfLife } from '../../lib/signsOfLife';
import { useRouteSurfaceActive, useRouteSurfaceWindowEvent } from '../../lib/routeSurfaceActivity';
import { useIsDesktop } from '../../lib/useIsDesktop';
import { loadVoiceContext, voiceContextFromMessages, type VoiceContextSource } from '../../lib/voiceContext';
import { isUnshownInput, needsHarnessProvenanceReconcile } from '../../lib/chatTrigger';
import type { FailureRetryOptions } from './FailureRetry';
import { ResetConversationDialog } from './ResetConversationDialog';
import { LazyDialog } from '../ui/lazy-dialog';
import { LazyRestorePointsPanel } from './LazyRestorePointsPanel';
import { RestorePointReturnToast } from './RestorePointReturnConfirm';
import {
  onRestorePointsSettingChanged,
  type RestorePointReturnResult,
  type RestorePointsSettingStatus,
} from './restorePointsApi';
import { onContextRewriteSettingChanged } from '../settings/experimental/contextRewriteApi';
import { isBotResetSupported, requestResetConversation, resetConversationErrorKey } from '../../lib/botReset';
import { requestFailureRetry, retryAdmitted } from '../../lib/failureRetryRequest';
import { useFileDrop } from '../../lib/useFileDrop';
import { quoteText } from '../../lib/quoteText';
import { canBeQuoted, quoteOf } from '../../lib/messageQuotes';
import { markWords, passages, passagesOf, placed, type QuotedPassage } from '../../lib/passages';
import type { SelectedWords } from './SelectionQuoteToolbar';
import { sameQuote } from '../../lib/draftWithQuote';
import { nativeHapticImpact } from '../../lib/native';
import { ReactionTaps, withTapped, type Tapped } from '../../lib/reactions';
import type { Passage } from '../../lib/letters';
import { givingWay } from '../../lib/wordPlaces';
import { quoteToSend, sessionDraftQuotes } from '../../lib/sessionDraftQuotes';
import { DraftQuote } from './MessageQuote';
import { applyMessageUpdate, isTranscriptWindowDisjoint, mergeById, insertMessageOrdered, reconcileWorkbenchClaimedDeliveries } from '../../lib/transcriptOrder';
import {
  applyMessageUpdateById,
  withStanding,
  createVisitRevisionTracker,
  drainPendingUnheldRevisions,
  fenceWindowAgainstHeld,
  heldRevisionForMessage,
  heldRevisionMetadata,
  isElementPartlyInScrollViewport,
  latestHeldBotRevision,
  otherHeldRevisions,
  parseHeldRevision,
  recordPendingUnheldRevision,
  revisionOf,
  SEEN_REVISIONS_COALESCE_MS,
  type HeldRevision,
  type VisitRevisionTracker,
} from '../../lib/messageRevision';
import { useReviseLatestEnabled } from '../../lib/useReviseLatestEnabled';
import { useTopicListSearch } from '../../lib/topicList/useTopicList';
import type { TopicPlace } from '../../lib/topicList/types';
import { ChatTopicMoveHost } from './topics/ChatTopicMoveHost';
import { isMovableTopicSession } from './topics/topicMenuPolicy';
import { usePartnerRoute } from './bots/usePartnerRoute';
import {
  abandonCarriedKeyboard,
  isKeyboardCarried,
  isTouchCapableDevice,
  takeCarriedKeyboard,
} from '../../lib/softKeyboard';
import { uploadWorkbenchAttachment } from '../../lib/workbenchUpload';
import {
  sessionDraftAttachmentsCache,
  type SessionDraftAttachment,
} from '../../lib/sessionDraftAttachmentsCache';
import {
  buildPendingUpdatePayload,
  clearAdoptedSession,
  composerKeyForSession,
  discardPendingTopic,
  dismissPendingTopicUncertain,
  hasPendingVoiceForSession,
  isPendingTopicId,
  markPendingTopicAdopted,
  openedEmptyTokenOf,
  peekAdoptedSession,
  pendingTopicReaderEpoch,
  pendingTopicVersion,
  readPendingTopic,
  retryPendingTopicCreate,
  setPendingTopicSending,
  startPendingTopicCreate,
  subscribePendingTopic,
  updatePendingTopicDraft,
  updatePendingTopicMeta,
  updatePendingTopicRoute,
  updatePendingTopicStagedFiles,
} from '../../lib/pendingTopicCreate';
import { useLatestRef } from '../../lib/useLatestRef';
import { readVoiceTakesOrNull } from '../../lib/voiceTakeStore';
import type { MentionSearchResult } from './MentionEditor';
import { buildContactMentionEntries, type ContactMentionEntry } from './contacts/friendsModel';
import { ChatMailFriendsContext } from './letters/chatMailFriendsContext';
import { useFriends } from './letters/useFriends';
import { archiveSessionShortcutLabel, isArchiveSessionChord, isArchiveSessionKeydown } from './chatShortcuts';
import { ChatFindBar, ChatFindLoadingPill } from './ChatFindBar';
import { loadRestoredLatestWindow, useChatFind, type ReloadLatestWindowOptions, type WindowSliceSnapshot } from './useChatFind';
import { rowInView, useConversationBot } from './useConversationBot';
import { bindFrameChord } from '../apps/windowChords';
import { useSessionActions } from './useSessionActions';
import { useShowPageAnnotation } from './useShowPageAnnotation';
import { ArchivedChatBar } from './ArchivedChatBar';
import { useArchivedSessionRestore } from './useArchivedSessionRestore';
import { isPartnerTopicId } from '../../lib/partnerTopicId';
import { isEndedTopic, isSessionArchivedConflict, isSessionArchivedError, isSessionReadOnly, isShowPageActive, markSessionArchived, markSessionRestored, sessionReadOnlyReason } from './sessionArchived';
import { bySessionWriteGroup, commitSessionRowWrite, createSessionRowRefreshGate, mergeSessionPatchWrites, recordSessionRowWrite, releaseSessionRowWrite, sessionPatchWriteStandsAlone, sessionRowWithBootstrapFallback, useChatSessionRow, type SessionPatchWrite as SharedSessionPatchWrite, type SessionWriteGroup } from './sessionRowRefresh';
import { chatSessionViewState } from './chatSessionViewState';
import { useChatSnapshot } from './useChatSnapshot';
import { useSteerSessionMessages } from './useSteerSessionMessages';
import type { TopicRowData } from '@/lib/topicList/types';
import { latestFromInboxRow, listedSession, sessionFromList, type ChatListSeed } from './chatListSeed';
import { ChatPageSkeleton } from './ChatTranscriptSkeleton';
import { Skeleton } from '../ui/skeleton';
import { clientMessageIdOf, clientMessageMetadata, newClientMessageId, STEERING_STATES, type PendingSendPlace, usePendingSends } from './usePendingSends';
import type { ChatSnapshot } from '../../lib/chatSnapshots';
import {
  getConfirmedHomeIdentity,
  isDocumentHomeMismatched,
  LOCAL_HOME_MARK,
  needsHomeRevalidationWait,
  prepareWorkSendOrigin,
  readDocumentHomeMark,
  resolveWorkSendOriginSync,
  sameHomeIdentity,
} from '../../lib/homeIdentity';
import { getLocalSnapshotPrincipal } from '../../lib/localSnapshots';
import { claimUnacknowledgedSends, forgetUnacknowledgedSend, isChatOpen, onSendReleased, rememberSend, rememberSendForScope, releaseSend, settleSend, unacknowledgedSends, type UnacknowledgedSend } from '../../lib/unacknowledgedSends';
import { isCertainSendRefusal, isRetiredDuplicateReplay, noteCertainSendRefusal } from '../../lib/voiceSendIdentity';
import { deleteVoiceTake, type VoiceTake } from '../../lib/voiceTakeStore';
import { useKeptVoiceTakes } from '../voice/useKeptVoiceTakes';
import { AttachmentDownloadAnchor } from '../ui/attachment-downloads';
import { ImageViewerProvider } from '../ui/image-viewer';
import { FileViewerProvider } from '../ui/file-viewer';
import { MediaSessionContext } from '../ui/media-session-context';
import { ChatAwayNotice, ChatOfflineNotice } from './ChatOfflineState';
import { useServiceReadiness } from '../../lib/useServiceReadiness';
import { readLocalStoreAround, readLocalStoreOlder } from '../../lib/localStore';
import { VaultApprovalFloat, VaultChatRequests } from '../ui/vault-chat-requests';
import { VaultProvisionDialogProvider } from '../ui/vault-request-card';
import { usePendingVaultRequests } from '../../lib/usePendingVaultRequests';
import { useCoalescedWrite } from '../../lib/useCoalescedWrite';
import { hasInAppBackEntry } from '../../lib/navigationHistory';
import type { ComposerAttachment, ComposerHandle } from './Composer';
import type { MentionReference } from '../../lib/mentions';
import { activityGroupsForForeground, activityRowFromMessage, hasUnconfirmedHostedInterruption, groupFromWire, initialLiveActivity, isActivityMessageType, liveActivityReducer, type ActivityForeground, type ActivityGroup, type ActivityRow, type LiveActivityEvent, type LiveActivityState, type TurnActivityGroupWire } from '../../lib/agentActivity';
import { errorMessage } from '@/lib/errorMessage';
import { pendingInitialMessageHandoff } from '@/lib/chatInitialMessage';
import { sessionAgentBackend, sessionAgentDisplayName } from './sessionAgentName';
import { ActivityStrip, PendingSendLine, QueueRow, QueueStrip } from './ChatQueueAndActivity';
import { UnconfirmedRows } from './ChatUnconfirmedRows';
import { isSendingRow, isUnconfirmedRow, isWaitingRow, resendParts } from '../../lib/unconfirmedRow';
import { ChatHeaderBar, ChatRoutePicker, Compose, type TitleFieldHandle } from './ChatHeaderAndCompose';
import { MAX_RETAINED_MESSAGES, OLDER_PAGE_SIZE, Transcript } from './ChatTranscript';
import { ChatMissing, MessageRow, ThinkingBubble, type MessageRowProps } from './ChatMessageRow';
import { ToolRewriteProvider } from './ToolRewriteLink';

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

/** How long the same words, pressed again after an uncertain answer, are the same message. */
const SAME_SEND_MS = 3 * 60_000;
/** A send whose answer left open whether the server holds it; `known` are the rows that stood there before it. */
type UncertainSend = { same: string; clientId: string; at: number; known: ReadonlySet<string> };

const emptyRuntimeState = (): SessionRuntimeState => ({
  in_flight: false,
  foreground: 'idle',
  native_turn_started: false,
  pending_input_count: 0,
  background_activities: [],
  pending_activity_output_count: 0,
  connection: 'unknown',
});

/** Whether a `POST /messages` body carries a complete transcript row we can
 *  install in place of the optimistic pending send. A 202 delivery ack whose
 *  snapshot was cleared on acceptance can omit `type`, `author`, or `text`;
 *  installing it would pin an empty bubble under the real `id` and cause
 *  subsequent `message.new` and `reconcile` reads to skip it as a duplicate.
 *  Nor is a claimed one complete: it is the send alone, and the Turn may take it together with
 *  others as one message, or not begin at all. */
const isCompleteSentRow = (
  candidate: unknown,
  sentText: string,
): candidate is WorkbenchMessage => {
  if (!candidate || typeof candidate !== 'object') return false;
  const row = candidate as Record<string, unknown>;
  if (typeof row.id !== 'string' || !row.id) return false;
  if (typeof row.type !== 'string' || !isTranscriptMessage({ type: row.type })) return false;
  if (typeof row.author !== 'string' || !row.author) return false;
  if (row.state === 'claimed') return false;
  if (sentText.trim().length > 0 && (typeof row.text !== 'string' || !row.text.trim())) {
    return false;
  }
  return true;
};

const backgroundActivitySignature = (
  state: Pick<SessionRuntimeState, 'background_activities' | 'pending_activity_output_count'>,
): string => {
  const items = (state.background_activities ?? [])
    .map((item) => JSON.stringify([item.id, item.status, item.updated_at]))
    .sort()
    .join(',');
  return `${state.pending_activity_output_count ?? 0}|${items}`;
};

const EMPTY_QUEUE_ROWS: WorkbenchMessage[] = [];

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

// Restoring an unanswered send (lib/unacknowledgedSends): how far older history is
// read for one the instance may hold, and how soon a refused restore is tried again.
const RESTORE_MAX_OLDER_PAGES = 10;
const RESTORE_CLOCK_SKEW_MS = 15 * 60_000;
const RESTORE_RETRY_MS = 1_000;
const RESTORE_RETRY_MAX_MS = 60_000;

// Display label for the archive chord (⇧⌘D / Ctrl+Shift+D). Resolved once at
// module load — the platform can't change mid-session — and shown as the archive
// row's hint so the shortcut is discoverable instead of folklore.
const ARCHIVE_SHORTCUT_LABEL = archiveSessionShortcutLabel();

// The client id of a message sent again: made from the old row's own id, so that it goes out once
// however many pages press.
const RESEND_ID_PREFIX = 'resend:';

// Drain unsent seen_revisions in <=20-item batches via standalone `mark_read: false` calls.
// Kept at module scope so the recursive continuation never triggers a React Compiler bailout.
function drainSeenRevisionsBatches(
  api: ReturnType<typeof useApi>,
  sid: string,
  tracker: VisitRevisionTracker,
  rows: readonly WorkbenchMessage[],
  getActiveRows: (targetSessionId: string) => readonly WorkbenchMessage[] | null,
): void {
  const batch = tracker.takeUnsentSeenRevisions(rows);
  if (batch.entries.length === 0) return;
  void api
    .markSessionRead(sid, undefined, {
      handleError: false,
      seenRevisions: batch.entries,
      markRead: false,
    })
    .then(
      (result) =>
        typeof result?.updated === 'number' ||
        Boolean(result?.unread_by_session) ||
        Boolean((result as { ok?: boolean } | null)?.ok),
      () => false,
    )
    .then((ok) => {
      batch.finish(ok);
      // After a success, drain any remaining >20 batch for the same Session
      // (including after switching away); after a failure, do not loop.
      if (ok) {
        drainSeenRevisionsBatches(api, sid, tracker, getActiveRows(sid) ?? rows, getActiveRows);
      }
    });
}

const INLINE_MEDIA_IMAGE_RE = /!\[[^\]]*\]\((\/api\/media\/[^)\s]+)\)/g;
const EMPTY_IMAGE_URLS: readonly string[] = [];
/** When a row came to where it stands. */
const placeOf = (row: WorkbenchMessage | undefined) => row?.delivered_at || row?.created_at || '';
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

const isQueueDeliveryFenced = (item: WorkbenchMessage) =>
  item.state === 'pending_steer' || item.state === 'steering' || item.state === 'reconciling_steer';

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
const scheduledEmptyTopicDiscards = new Map<string, number>();
const emptyTopicDiscardGeneration = new Map<string, number>();
/** Topics left untouched and so deleted. Their entry is still in the browser's history. */
const discardedEmptyTopics = new Set<string>();

const passedHistoryEntries = new Set<string>();

/** Back came to a topic that was never begun and is gone: it goes on to the page before it. With none before it the
 *  Inbox takes its place, or each further Back would end here again. An entry is passed once: who comes to it again
 *  came by Forward, and finds `children`, from where both ways are open. Key it by the entry: + can have put the same
 *  topic there twice. */
function PassOverDiscardedTopic({ entry, children }: { entry: string; children: React.ReactNode }) {
  const navigate = useNavigate();
  const [passing] = useState(() => !passedHistoryEntries.has(entry));
  const passed = useRef(false);
  useEffect(() => {
    if (!passing || passed.current) return;
    passed.current = true;
    passedHistoryEntries.add(entry);
    if (hasInAppBackEntry(window.history.state)) navigate(-1);
    else navigate('/inbox', { replace: true });
  }, [entry, navigate, passing]);
  return passing ? null : children;
}

const noopPendingSubscribe = () => () => {};
const zeroPendingVersion = () => 0;

// Retires any kept voice take for this chat whose uncertain `clientMessageId` is already present
// in `messages` or active `queue` rows, reusing `useKeptVoiceTakes` (one readonly read per target,
// refreshed only when the voice take store changes). Mounted beside the chat so `messages` updates
// never touch memoized Composer props, and opens nothing when no take carries a `clientMessageId`.
function KeptVoiceTakeReconciler({
  target,
  messages,
  queue,
}: {
  target: string | null;
  messages: WorkbenchMessage[];
  queue: WorkbenchMessage[];
}) {
  const takes = useKeptVoiceTakes(target);
  const deletingRef = useRef(new Set<string>());
  const indexed = useMemo(
    () => takes.filter((take): take is VoiceTake & { clientMessageId: string } => Boolean(take.clientMessageId)),
    [takes],
  );
  useEffect(() => {
    if (indexed.length === 0) return;
    const confirmed = new Set<string>();
    for (const row of messages) {
      const cid = clientMessageIdOf(row);
      if (cid) confirmed.add(cid);
    }
    for (const row of queue) {
      if (row.state === 'retired' && !isUnconfirmedRow(row)) continue;
      const cid = clientMessageIdOf(row);
      if (cid) confirmed.add(cid);
    }
    for (const take of indexed) {
      if (!confirmed.has(take.clientMessageId) || deletingRef.current.has(take.id)) continue;
      deletingRef.current.add(take.id);
      void deleteVoiceTake(take.id).finally(() => deletingRef.current.delete(take.id));
    }
  }, [indexed, messages, queue]);
  return null;
}

export const ChatPage: React.FC = () => {
  const { sessionId } = useParams<{ sessionId: string }>();
  const { t, i18n } = useTranslation();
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
  // A link to a message brings the window around it. A notification names one too, and opens the chat at its end.
  const linkedMessageRef = useRef<string | null>(null);
  useLayoutEffect(() => {
    linkedMessageRef.current = openedFromNotification ? null : deepLinkMessageId;
  }, [deepLinkMessageId, openedFromNotification]);
  const api = useApi();
  const {
    capabilities,
    readerPrincipal,
    homeMark: readerHomeMark,
    provisional: readerProvisional,
  } = useInstanceAuthorization();
  // A Bot's permanent conversation (docs/plans/bots.md D5): the header shows the
  // Bot, and the Session cannot be archived or renamed. The id namespace says so
  // before the Bot list has answered; the list supplies the face.
  const botsState = useBots();
  const { bots, listed: botsListed, canManage: canManageBots, displayName: botDisplayName, botForSession, botForHandle } = botsState;
  const botForHandleRef = useLatestRef(botForHandle);
  const isPendingCreate = isPendingTopicId(sessionId);
  // Subscribe to pending-topic updates only while rendering a pending topic so starting a new
  // topic from `+` never triggers a wasted full re-render of the outgoing ChatPage.
  const pendingStoreVersion = useSyncExternalStore(
    isPendingCreate ? subscribePendingTopic : noopPendingSubscribe,
    isPendingCreate ? pendingTopicVersion : zeroPendingVersion,
    zeroPendingVersion,
  );
  const composerKey = composerKeyForSession(sessionId);
  const pendingTopic = isPendingCreate ? readPendingTopic(sessionId) : null;
  const pendingPartner = pendingTopic?.partner ? botForHandle(pendingTopic.partner) ?? null : null;
  const pendingPartnerRoute = usePartnerRoute(isPendingCreate && pendingPartner ? pendingPartner.session_id : null);
  const adoptedOnRender = sessionId && !isPendingCreate ? peekAdoptedSession(sessionId) : null;
  const [sessionCanChat, setSessionCanChat] = useState(false);
  const canChat = capabilities.can_chat && (isPendingCreate || adoptedOnRender !== null || sessionCanChat);
  const canUseShowPages = capabilities.can_use_show_pages;
  const [showPageAccessResult, setShowPageAccessResult] = useState<{
    sessionId: string;
    probe: ShowPageAccessProbe;
  } | null>(null);
  const showPageAccessProbeGenerationRef = useRef(0);
  // This session's own unread state, plus the mark-read write. Scoped to
  // `sessionId` so unread churn on unrelated sessions never re-renders this
  // page, and `inboxSessions` is read post-commit via `inboxRef` only during
  // route-switch snapshot seeding. Neither needs the feed page.
  const inbox = useWorkbenchInbox({ feed: false, unreadSessionId: sessionId ?? null });
  const markInboxRead = inbox.markRead;
  const inboxRef = useLatestRef(inbox);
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
  const { session: loadedSession, installFromServer: installServerSession, applyLocal: applyLocalSession } =
    useChatSessionRow<WorkbenchSession>();
  const [agents, setAgents] = useState<VibeAgentBrief[]>([]);
  const [defaultAgentName, setDefaultAgentName] = useState<string | null>(null);
  const [pendingAgentsError, setPendingAgentsError] = useState(false);
  const [pendingAgentsLoading, setPendingAgentsLoading] = useState(false);
  const [pendingAgentsRetryTick, setPendingAgentsRetryTick] = useState(0);
  const mountedRef = useRef(true);
  useLayoutEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
    };
  }, []);
  const canChatRef = useLatestRef(capabilities.can_chat);
  const getProjectsTree = useWorkbenchProjectsSnapshotGetter();
  const pendingProjectDefault = useMemo(() => {
    if (!isPendingCreate || !pendingTopic?.projectId || pendingTopic.partner !== null) return null;
    const projects = getProjectsTree()?.projects;
    return projects?.find((p) => p.id === pendingTopic.projectId)?.default_agent ?? null;
  }, [getProjectsTree, isPendingCreate, pendingTopic]);
  const pendingDefaultAgent = useMemo(() => {
    if (!isPendingCreate || pendingTopic?.partner) return null;
    const botAgents = liveBotAgentNames({ bots, listed: botsListed });
    const selectable = agents.filter((agent) => isSelectableAgent(agent, botAgents));
    if (pendingProjectDefault?.agent_name) {
      const proj = selectable.find((agent) => agent.name === pendingProjectDefault.agent_name);
      if (proj) return proj;
    }
    if (defaultAgentName) {
      const def = selectable.find((agent) => agent.name === defaultAgentName);
      if (def) return def;
    }
    return selectable[0] ?? null;
  }, [agents, bots, botsListed, defaultAgentName, isPendingCreate, pendingProjectDefault, pendingTopic]);
  const optimisticPendingSession = useMemo<WorkbenchSession | null>(() => {
    if (!isPendingCreate || !pendingTopic || !sessionId) return null;
    const now = new Date().toISOString();
    const pendingTitle = pendingTopic.pendingMeta?.title ?? null;
    const pendingPinned = pendingTopic.pendingMeta?.pinned ?? false;
    if (pendingTopic.partner !== null) {
      return {
        id: sessionId,
        scope_id: pendingTopic.projectId ? `avibe::project::${pendingTopic.projectId}` : null,
        project_id: pendingTopic.projectId,
        title: pendingTitle,
        visibility: 'topic',
        partner: pendingTopic.partner,
        person_id: pendingPartner?.session_id ?? null,
        agent_id: pendingPartnerRoute.agent?.id ?? null,
        agent_name: pendingPartner?.agent_name ?? pendingPartnerRoute.agent?.name ?? null,
        agent_backend: pendingPartnerRoute.agent?.backend ?? 'vibey',
        agent_variant: pendingPartnerRoute.agent?.backend ?? 'vibey',
        model: pendingPartnerRoute.session?.model ?? pendingPartnerRoute.agent?.model ?? null,
        reasoning_effort:
          pendingPartnerRoute.session?.reasoning_effort ?? pendingPartnerRoute.agent?.reasoning_effort ?? null,
        speed: pendingPartnerRoute.session?.speed ?? null,
        status: 'active',
        pinned: pendingPinned,
        agent_status: 'idle',
        workdir: null,
        native_session_id: null,
        created_at: now,
        updated_at: now,
        last_active_at: now,
        metadata: { partner: pendingTopic.partner, opened_empty_by: 'pending' },
      };
    }
    const route = pendingTopic.pendingRoute;
    return {
      id: sessionId,
      scope_id: pendingTopic.projectId ? `avibe::project::${pendingTopic.projectId}` : null,
      project_id: pendingTopic.projectId,
      title: pendingTitle,
      visibility: 'foreground',
      agent_id: route?.agent_id ?? pendingDefaultAgent?.id ?? pendingProjectDefault?.agent_id ?? null,
      agent_name: route?.agent_name ?? pendingDefaultAgent?.name ?? pendingProjectDefault?.agent_name ?? null,
      agent_backend: route?.agent_backend ?? pendingDefaultAgent?.backend ?? pendingProjectDefault?.agent_backend ?? null,
      agent_variant: route?.agent_variant ?? pendingDefaultAgent?.backend ?? pendingProjectDefault?.agent_variant ?? null,
      model: route?.model ?? pendingProjectDefault?.model ?? pendingDefaultAgent?.model ?? null,
      reasoning_effort:
        route?.reasoning_effort ?? pendingProjectDefault?.reasoning_effort ?? pendingDefaultAgent?.reasoning_effort ?? null,
      speed: route?.speed ?? null,
      status: 'active',
      pinned: pendingPinned,
      agent_status: 'idle',
      workdir: null,
      native_session_id: null,
      created_at: now,
      updated_at: now,
      last_active_at: now,
      metadata: { opened_empty_by: 'pending' },
    };
  }, [
    isPendingCreate,
    pendingDefaultAgent,
    pendingPartner,
    pendingPartnerRoute.agent,
    pendingPartnerRoute.session,
    pendingProjectDefault,
    pendingStoreVersion,
    pendingTopic,
    pendingTopic?.pendingMeta,
    pendingTopic?.pendingRoute,
    sessionId,
  ]);
  const session = isPendingCreate ? optimisticPendingSession : (loadedSession ?? adoptedOnRender);
  const sessionIsBotMain = Boolean(
    session
    && sessionId
    && !isPartnerTopicId(sessionId)
    && session.id === sessionId
    && session.visibility !== 'topic'
    && (session.metadata?.kind === 'bot' || session.metadata?.kind === 'main'),
  );
  const mainChat = isBotSessionId(sessionId) || Boolean(botForSession(sessionId)) || sessionIsBotMain;
  const mainChatRef = useLatestRef(mainChat);
  const editedSessionIdRef = useRef<string | null>(null);
  const pendingAdoptedPatchRef = useRef<{
    sessionId: string;
    changes: Partial<WorkbenchSession>;
  } | null>(null);
  const inFlightAdoptedPatchRef = useRef<{
    sessionId: string;
    promise: Promise<boolean>;
  } | null>(null);
  const pendingImmediateSendRef = useRef<{
    sessionId: string;
    text: string;
    attachments: ComposerAttachment[];
    references?: MentionReference[];
    metadata?: Record<string, unknown>;
    startReaderEpoch: number;
    resolve: (outcome: boolean | 'kept') => void;
  } | null>(null);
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
  // A partner is one person with many rooms: its main chat, and its topics. What is said and given is the same
  // in each, by the same code. A topic has a title of its own, and can be moved and archived. What belongs to the
  // person stands in the main chat alone: that it works, the steps, what became of them, what runs in the background.
  const partnerTopic = session?.visibility === 'topic';
  const archivedPartnerTopicRef = useLatestRef(partnerTopic && readOnlyReason === 'archived');
  const topicPartner = partnerTopic ? session.partner ?? null : null;
  // A topic whose partner has been taken out of the partners: what was said stays, nobody answers.
  // The server marks this per partner identity (`person_id: null`), and once the roster has loaded
  // a missing handle also catches a removal observed live in the same tab.
  const partnerGone = Boolean(
    partnerTopic
    && !isPendingCreate
    && (session.person_id === null || (botsListed && topicPartner !== null && !botForHandle(topicPartner))),
  );
  const endedTopicHasOnlineShowPage = isEndedTopic(session);
  const endedTopic = endedTopicHasOnlineShowPage && !partnerGone;
  const endedTopicRef = useLatestRef(endedTopic);
  const closed = readOnly && !endedTopic;
  // Ending a partner topic keeps its Show Page online (only an archived Project shuts it),
  // even after the partner itself has been removed; keep framing/opening allowed for an
  // already-existing page while disabling creation (`ensure`) and annotation when `partnerGone`.
  const showPageClosed = readOnly && !endedTopicHasOnlineShowPage;
  const writable = canChat && !closed;
  const canSend = writable && !partnerGone;
  const canReadShowPageDetail = canUseShowPages && canChat && !isPendingCreate;
  const canCreateShowPage = canReadShowPageDetail && !partnerGone;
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
  const botConversation = mainChat || partnerTopic;
  // Contacts in the `@` picker and in-chat contact proposal cards belong solely to a partner's
  // rooms and share one `useFriends` read for the whole page.
  const mailFriendsEnabled = botConversation && !closed && !partnerGone;
  const mailFriends = useFriends({ enabled: mailFriendsEnabled });
  const contactMentionEntries = useMemo<readonly ContactMentionEntry[]>(
    () => (mailFriendsEnabled ? buildContactMentionEntries(mailFriends.friends, mailFriends.own) : []),
    [mailFriendsEnabled, mailFriends.friends, mailFriends.own],
  );
  const answers = useConversationBot(botsState, { sessionId, mainChat, topic: partnerTopic, partner: partnerGone ? null : topicPartner });
  const { detailsHidden, served: servedHidden, lastDetailAt, noteServed, noteDetail } = answers;
  const metadataWritable = sessionCanChat && !readOnly;
  const sessionStatusRef = useLatestRef(session?.status ?? null);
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
    { disabled: !sessionId || !canSend },
  );

  // Show Page toggle: swap the chat surface (transcript + composer, NOT the
  // header bar) for this session's Show Page in an iframe, and back. Declared
  // before the composer bridge target, which depends on showPageMode.
  const [showPageMode, setShowPageMode] = useState(false);
  const [showPageBusy, setShowPageBusy] = useState(false);
  const [showPageViewResolved, setShowPageViewResolved] = useState(false);
  const [cachedBootstrapConfig, setCachedBootstrapConfig] = useState<unknown>(null);
  // A message the reader sends is steered into the running Turn, rather than queued behind it, in a
  // Bot's conversation always and in any other Session when Settings › Messages says so: the one place
  // the page decides where such a send is drawn and what the composer promises.
  const steerSetting = useSteerSessionMessages(cachedBootstrapConfig);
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
  // Sessions whose page was created but whose visualize sentence never reached the
  // composer (it was sending or voice owned the draft): stage it on the next open
  // (the page row already exists, so `existed` alone would never offer it again).
  const showPagePromptPendingRef = useRef<Set<string>>(new Set());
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
  // render that flips ``closed``. An effect would first commit one frame with
  // the chat surface still hidden and the iframe already gone — a blank chat.
  const showPageAccessDenied = showPageRestoreAccess === 'deny';
  const showPageActive = isShowPageActive(showPageClosed, showPageMode, showPageAccessDenied);
  // The voice chord belongs to the active Chat page, not to whichever child
  // happens to hold focus. Capture lets it win before the rich editor handles a
  // user-configured chord such as Ctrl+Z. Starting remains limited to a writable,
  // visible Chat surface; once recording, Composer still accepts the chord as
  // Finish after focus moves elsewhere in this document.
  const voiceShortcutCanStart = routeSurfaceActive && pageActive && canSend && !showPageActive;
  // The single capture-phase chat keydown listener: skip while a carried-keyboard shield stands.
  useRouteSurfaceWindowEvent('keydown', (event) => {
    if (isKeyboardCarried()) return;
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
    // That settles the view, also when the answer is here before the chat itself: until it is settled
    // nothing in this chat counts as read.
    setShowPageViewResolved(true);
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
    if (!sessionId || !canUseShowPages || isPendingTopicId(sessionId)) return undefined;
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

  // Chat-selection toolbar actions. "Quote" puts the selected words into the
  // composer, at the cursor; "New session" forks this session and seeds the
  // fork's draft with them, then navigates to it.
  const onDraftChangeRef = useRef<(text: string) => void>(() => undefined);
  const setDraftQuote = useCallback((quote: MessageQuote | null) => {
    if (!sessionId) return;
    sessionDraftQuotes.set(sessionId, quote);
    onDraftChangeRef.current(composerRef.current?.readText() ?? '');
  }, [sessionId]);
  const dropDraftQuote = useCallback(() => setDraftQuote(null), [setDraftQuote]);
  const quoteMessage = useCallback((message: WorkbenchMessage) => {
    setDraftQuote(quoteOf(message));
    composerRef.current?.focusInput();
  }, [setDraftQuote]);
  const quoteSelectionToComposer = useCallback(
    (words: SelectedWords, message?: WorkbenchMessage) => {
      const { text, marked } = markWords(words.text, i18n?.language ?? '');
      const around = composerRef.current?.insertText(marked);
      composerRef.current?.focusInput();
      // Words across several messages, or no one's in this chat, are only words.
      if (!sessionId || !around || !canBeQuoted(message)) return;
      // Marks inside the words have changed their form: then the message writes them otherwise than the box.
      const source = words.source ?? (text === words.text ? undefined : words.text);
      passages.add(sessionId, {
        ...words, ...(source ? { source } : {}), ...(message.revision ? { revision: message.revision } : {}), message_id: message.id, text,
      }, around);
    },
    [i18n?.language, sessionId],
  );
  const aboveComposer = useMemo(() => (sessionId ? <DraftQuote sessionId={sessionId} onDrop={dropDraftQuote} /> : null), [sessionId, dropDraftQuote]);
  const searchTopicList = useTopicListSearch();
  // Whom a new topic about this passage is with. A partner is asked itself, never a copy of it.
  const askedPartner = !partnerGone
    ? (topicPartner ? botForHandle(topicPartner) : mainChat ? botForSession(sessionId) : undefined)?.handle ?? null
    : null;
  const askedProjectId = partnerTopic ? session?.project_id ?? null : null;
  const askInNewSession = useCallback(
    async (text: string) => {
      if (!sessionId) return;
      if (askedPartner) {
        // Beside this one, in the same Project: create immediately and seed the quote draft.
        const entry = startPendingTopicCreate({
          api,
          partner: askedPartner,
          projectId: askedProjectId,
          initialDraft: quoteText(text) + ' ',
          fallbackError: t('newSession.createFailed'),
          partnerGoneError: t('topics.new.partnerGone'),
        });
        navigate(`/chat/${encodeURIComponent(entry.id)}`);
        return;
      }
      try {
        const forked = await api.forkSession(sessionId);
        if (!forked?.id) return;
        // setSessionDraft returns {ok:false} when the server did not store the
        // text (it doesn't throw). This browser usually still holds it, and the
        // fork then opens with it; only a lost selection keeps the user here.
        // Trailing space so typing continues separated from the quote.
        const saved = await api.setSessionDraft(forked.id, quoteText(text) + ' ');
        if (!saved?.ok && !api.getCachedSessionDraft(forked.id)) {
          showToast(t('chat.selection.askFailed'), 'error');
          return;
        }
        navigate(`/chat/${encodeURIComponent(forked.id)}`);
      } catch {
        showToast(t('chat.selection.askFailed'), 'error');
      }
    },
    [sessionId, askedPartner, askedProjectId, api, navigate, showToast, t],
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
      sessionId && session != null && !showPageActive && canSend
        ? { sessionId, insertSessionReference }
        : null,
    [sessionId, session, showPageActive, canSend, insertSessionReference],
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

  const [messages, setMessages] = useState<WorkbenchMessage[]>([]);
  const reviseLatestEnabled = useReviseLatestEnabled();
  const [moveDialogSessionId, setMoveDialogSessionId] = useState<string | null>(null);
  const chatSurfaceVisible =
    pagePresented &&
    routeSurfaceActive &&
    !showPageActive &&
    !(isDesktop && foregroundAppWindowId !== null);
  // Per-visit tracker for the since-line memo (`messageId@revision`) and shown
  // revisions (reset when ChatPage unmounts or switches to another session).
  const visitRevisions = useMemo(() => {
    void sessionId;
    return createVisitRevisionTracker();
  }, [sessionId]);
  // Newest unheld live rewrite (`revision > 1`) per id for this visit, applied
  // through the fence once a row with that id enters `messages`.
  const pendingUnheldRevisionsRef = useRef(new Map<string, WorkbenchMessage>());
  useEffect(() => {
    const pending = pendingUnheldRevisionsRef.current;
    if (pending.size === 0 || !messages.some((row) => pending.has(row.id))) return undefined;
    let cancelled = false;
    queueMicrotask(() => {
      if (cancelled) return;
      const snapshot = new Map<string, WorkbenchMessage>();
      for (const row of messages) {
        const buffered = pending.get(row.id);
        if (buffered) {
          snapshot.set(row.id, buffered);
          pending.delete(row.id);
        }
      }
      if (snapshot.size === 0) return;
      setMessages((current) => drainPendingUnheldRevisions(current, snapshot));
    });
    return () => {
      cancelled = true;
    };
  }, [messages]);
  // Coalesced standalone `seen_revisions` flush scheduler (wired next to the ordinary mark-read effect).
  const scheduleSeenRevisionsFlushRef = useRef<() => void>(() => undefined);
  const handleRevisionShown = useCallback(
    (messageId: string, revision: number) => {
      visitRevisions.markRevisionShown(messageId, revision);
      scheduleSeenRevisionsFlushRef.current();
    },
    [visitRevisions],
  );
  const transcriptScrollRef = useRef<HTMLDivElement | null>(null);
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
      sessionId && sessionLoaded && canSend
        ? {
            sessionId,
            composerReady: composeReady({ sessionId, showPageActive, hydratedSessionId: hydratedTranscriptSessionId }),
            showChat: () => selectChatView(sessionId, true),
            appendLine: (text, surface) => composerRef.current?.appendLine(text, surface) ?? false,
            addFiles: (files, surface) => composerRef.current?.stageFiles(files, surface) ?? false,
          }
        : null,
    [sessionId, sessionLoaded, canSend, showPageActive, hydratedTranscriptSessionId, selectChatView],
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
  /** Counts the windows a link put on screen, so an older page still on its way does not join another stretch. */
  const linkWindowRef = useRef(0);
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
  // Its first read got no answer yet and goes on by itself: the words come from the open chat's own notice, after its wait.
  const [offlineUnanswered, setOfflineUnanswered] = useState(false);
  const setOfflineSessionId = useCallback((id: string | null, unanswered = false) => {
    offlineSessionIdRef.current = id;
    setOfflineSessionIdState(id);
    setOfflineUnanswered(id !== null && unanswered);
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
  // Held-revision witnesses for this chat's composer (hold-to-talk press and
  // kept voice take Send click): what is held right now, or null when the
  // switch is off, the window is historical, or no Bot message carries a revision.
  const readHeldRevisions = useCallback(
    () => (reviseLatestEnabled && !historicalWindowRef.current ? heldRevisionMetadata(messagesRef.current) : null),
    [reviseLatestEnabled],
  );
  const oldestLoadedIdRef = useRef<string | null>(null);
  const newestLoadedIdRef = useRef<string | null>(null);
  // Owned here but driven by the Transcript scroller (which reads/writes it in
  // handleScroll / scrollToBottom): true while the viewport is following the live
  // tail. The retained-window trim reads it to decide which end is safe to drop —
  // dropping the oldest rows is invisible only when the reader is pinned to the
  // bottom, far below them.
  const followingTailRef = useRef(true);
  const readerRestRef = useRef<(() => Promise<void>) | null>(null);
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
  // The message the chat was asked to open at, and whether it stood at its end then, as a chat just opening does.
  const tappedRef = useRef<{ id: string; atEnd: boolean } | null>(null);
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
  const [restorePointsStatus, setRestorePointsStatus] = useState<RestorePointsSettingStatus>({
    enabled: false,
    return_available: false,
  });
  const [contextRewriteEnabled, setContextRewriteEnabled] = useState(false);
  const [restoreReturnToast, setRestoreReturnToast] = useState<{ sessionId: string; message: string } | null>(null);
  useEffect(
    () => onRestorePointsSettingChanged((next) => {
      setRestorePointsStatus((prev) => ({
        enabled: next.enabled,
        return_available: next.return_available || prev.return_available,
      }));
    }),
    [],
  );
  useEffect(
    () => onContextRewriteSettingChanged((next) => {
      setContextRewriteEnabled(next.enabled);
    }),
    [],
  );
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
  const graceRetryAllowedRef = useRef(false);
  const syncTurnStateRef = useRef<(() => void) | null>(null);
  const clearGraceResync = useCallback(() => {
    graceRetryAllowedRef.current = false;
    if (graceResyncRef.current !== null) {
      window.clearTimeout(graceResyncRef.current);
      graceResyncRef.current = null;
    }
  }, []);
  // Mark a turn as live: bump the epoch + stamp the time, then show Stop. Used by
  // every "a turn is starting now" path so clear-on-idle stays race-safe. Also sets
  // ``workingRef`` synchronously so a settle refresh in the same tick reads it.
  const markWorking = useCallback(() => {
    clearGraceResync();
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
  }, [clearGraceResync, dispatchLive]);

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
  // What the server holds apart from the queue proper: typed messages whose delivery stayed unconfirmed
  // after their Turn ended. They hold nothing back, so nothing below treats them as queued. (Rows still
  // being steered in, with no receipt yet, stay in the queue for its controls, but are drawn in the same
  // place as those.)
  const heldQueue = useMemo(
    () => (queue.length === 0 ? EMPTY_QUEUE_ROWS : queue.filter((row) => !isUnconfirmedRow(row) && !isWaitingRow(row))),
    [queue],
  );
  // Sent, and not handed over yet: they stand in the chat, where he sent them (not in an older part of it).
  const waitingRows = useMemo(
    () => (!historicalWindow && queue.some(isWaitingRow) ? queue.filter(isWaitingRow) : EMPTY_QUEUE_ROWS),
    [historicalWindow, queue],
  );
  // Those of them a Turn has taken: the queue no longer lists them, and the transcript shows them only once a
  // read of it begun after that lands (or their Message comes). Until then they stay where they stand.
  const [takenRows, setTakenRows] = useState<{ row: WorkbenchMessage; afterTranscriptRead: number }[]>([]);
  const standingRows = useMemo(() => {
    if (historicalWindow || takenRows.length === 0) return waitingRows;
    const listed = new Set(queue.map((row) => row.id));
    return [...waitingRows, ...takenRows.filter(({ row }) => !listed.has(row.id)).map(({ row }) => row)];
  }, [historicalWindow, queue, takenRows, waitingRows]);
  const [resendingIds, setResendingIds] = useState<ReadonlySet<string>>(() => new Set());
  const resendingRef = useRef(new Set<string>());
  const unconfirmedRows = useMemo(
    () => queue.filter((row) => isUnconfirmedRow(row) && !resendingIds.has(row.id)),
    [queue, resendingIds],
  );
  const userWaitingInTranscript = queue.some((row) => !isUnconfirmedRow(row) && (isWaitingRow(row) || (STEERING_STATES.has(String(row.state ?? '')) && (row.source ?? row.author) === 'user')));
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
  // Scope initialDraft to the session it belongs to so reusing ChatPage across
  // /chat/:sessionId (e.g. pressing + from an open chat with a saved draft) can
  // never hand another conversation's draft into a freshly mounted Composer.
  const [initialDraftEntry, setInitialDraftEntry] = useState<{
    sessionId: string | null;
    text: string | null;
  }>({ sessionId: null, text: null });
  const initialDraft = isPendingCreate
    ? (pendingTopic?.initialDraft ?? null)
    : (initialDraftEntry.sessionId === (sessionId ?? null)
      ? initialDraftEntry.text
      : (adoptedOnRender ? api.getCachedSessionDraft(adoptedOnRender.id) : null));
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
  // A room of a partner shows its own words, but the work, the queue and the model are the partner's:
  // their events carry the id of its Session.
  const personIdRef = useLatestRef(
    session?.id === sessionId
      ? session?.person_id ?? (session?.partner ? botSessionIdForHandle(session.partner) : sessionId)
      : sessionId,
  );
  // Until the row of a topic is here the page cannot tell whose it is. Whom else it was told of since it asked is kept:
  // if that is its partner, the answer may be older than what was told (see ``refresh``).
  const toldOfOthersRef = useRef(new Set<string>());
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
  // The Session list's live rows (the pulsing status dot), read imperatively
  // without subscribing to tree updates or activating the tree: whatever the
  // sidebar or Projects page already loaded.
  const paintChatSnapshot = useCallback((snapshot: ChatSnapshot, partial: boolean) => {
    // A chat remembered on its Show Page reopens there: no transcript flash first.
    if (!showChatSignal && !openedFromNotification && readChatViewMode(snapshot.session.id) === 'show-page') return false;
    setMessages((prev) => (prev.length === 0 ? snapshot.messages : prev));
    setOlderCursor((prev) => prev ?? snapshot.next_before_id);
    if (liveRowRouteRef.current !== snapshot.session.id) {
      rowFromSnapshotRef.current = true;
      installServerSession(snapshot.session);
    }
    const listed = listedSession(getProjectsTree(), snapshot.session.id, snapshot.session.project_id);
    // From the lists alone the chat grant may not be known yet: the instance's says whether
    // this reader may chat at all, a topic's row whether it may here (others only read a
    // partner's topic), and the bootstrap may only narrow it.
    const topicGrant = (listed as Partial<TopicRowData> | null)?.capabilities?.can_chat;
    setSessionCanChat(partial ? capabilities.can_chat && topicGrant !== false : snapshot.can_chat);
    // A run the list already shows opens as running: the dots and Stop are in
    // place at once, and the bootstrap's turn state corrects them. The list's
    // live row wins over the snapshot's; a Session it shows idle opens idle.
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
  }, [showChatSignal, openedFromNotification, installServerSession, getProjectsTree, capabilities.can_chat]);
  // What the lists say about a chat (chatListSeed), for a chat opened with no
  // cached copy as recent: its row from the Projects tree, else from its Inbox
  // row and its Bot, and from the Inbox row its newest message.
  const knownFromLists = useCallback((id: string): ChatListSeed | null => {
    const inboxRow = inboxRef.current.inboxSessions?.find((row) => row.session_id === id) ?? null;
    const bot = inboxRow?.partner
      ? botForHandle(inboxRow.partner)
      : botForSession(id);
    const session = listedSession(getProjectsTree(), id, inboxRow?.project_id ?? null)
      ?? (inboxRow || bot ? sessionFromList(id, inboxRow, bot?.agent_name || null, bot?.session_id ?? null) : null);
    if (!session) return null;
    return { session, latest: inboxRow ? latestFromInboxRow(inboxRow) : null };
  }, [inboxRef, getProjectsTree, botForHandle, botForSession]);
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
    whenReaderRests: () => readerRestRef.current?.(),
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
    sendingIds: sendingRowIds,
    sendingSpoken,
    add: addPendingSend,
    answer: answerPendingSend,
    settle: settlePendingSend,
  } = usePendingSends(sessionId, messages, heldQueue, { steeringInTranscript: botConversation || steerSetting, waiting: standingRows });
  // The person's own steers with no receipt yet, drawn as sending rows before the unconfirmed ones. They
  // come from the strip's rows, which already leave out what the transcript shows.
  const sendingRows = useMemo(() => stripRows.filter(isSendingRow), [stripRows]);
  const steerRows = useMemo(() => [...sendingRows, ...unconfirmedRows], [sendingRows, unconfirmedRows]);
  // The eyes are on one message of the chat. When his last one waits in the strip, they are there.
  const seenInStrip = useMemo(() => stripRows.reduce<string | null>((last, { seen_at: at, seen_over: over }) => (at && !over && (!last || at > last) ? at : last), null), [stripRows]);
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
  /** The last send whose answer did not say whether the server holds it (a 5xx, a lost connection). */
  const uncertainSendsRef = useRef(new Map<string, UncertainSend>());
  // What the server settled as not delivered: those words said again are a new message.
  const queueRowsRef = useRef(queue);
  useEffect(() => { queueRowsRef.current = queue; }, [queue]);
  const voiceTakeTarget = sessionId && !isPendingTopicId(sessionId) ? sessionId : null;
  const bootstrapRequestGenerationRef = useRef(0);
  // Bootstrap, recovery, and jump-to-latest all return authoritative live-tail
  // snapshots. Order their successful commits through one generation so an
  // older response cannot restore a claimed projection after a newer
  // post-settlement snapshot removed it. A failed newer read does not suppress
  // an older successful fallback; the next successful generation still wins.
  const transcriptReadGenerationRef = useRef(0);
  const committedTranscriptReadGenerationRef = useRef(0);
  // A chat is first drawn from what this device knew, perhaps one message, and the server's first window, by
  // whichever read brings it, puts its history above that. A reader who pulls up at once is still moving the
  // page when it comes, and iOS takes back the write that would hold their place: they were left at the top of
  // that history, days back. So it goes in at rest, as an older page does. A link brings a window of its own
  // and waits for nothing. Undefined when nothing is to be waited for.
  const untilFirstWindowMayLand = useCallback(
    () => (isChatSnapshotPainted() && !linkedMessageRef.current ? readerRestRef.current?.() : undefined),
    [isChatSnapshotPainted],
  );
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
      setTakenRows((taken) => (
        taken.some((entry) => generation > entry.afterTranscriptRead)
          ? taken.filter((entry) => generation <= entry.afterTranscriptRead)
          : taken
      ));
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
  const reactionTapsRef = useRef(new ReactionTaps());
  const [tappedReactions, setTappedReactions] = useState<ReadonlyMap<string, readonly Tapped[]>>(new Map());
  const shownRows = useMemo(() => (
    tappedReactions.size ? transcriptRows.map((row) => tappedReactions.get(row.id)?.reduce(withTapped, row) ?? row) : transcriptRows
  ), [tappedReactions, transcriptRows]);
  // Revisions raised by a LIVE `message.updated` SSE event (never reads/bootstrap/catch-up).
  // Cleared in `useLayoutEffect` below, which runs right after Transcript's `afterCommit`.
  const liveRevisionsRef = useRef(new Map<string, number>());
  const isLiveRevision = useCallback(
    (id: string, revision: number) => liveRevisionsRef.current.get(id) === revision,
    [],
  );
  const getPendingLiveRevisions = useCallback(
    (): ReadonlyMap<string, number> => liveRevisionsRef.current,
    [],
  );
  useLayoutEffect(() => {
    const live = liveMessageIdsRef.current;
    if (live.size > 0) {
      const shown = new Set(transcriptRows.map((row) => row.id));
      for (const id of live) if (!shown.has(id)) live.delete(id);
    }
    if (liveRevisionsRef.current.size > 0) {
      liveRevisionsRef.current.clear();
    }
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
        setError(
          isSessionArchivedError(err)
            ? t(isPartnerTopicId(patchedId) ? 'topics.ended' : 'chat.archived.editBlockedReversible')
            : (errorMessage(err) ?? String(err)),
        );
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
      if (draftPendingRef.current?.sessionId === archivedSessionId) {
        const pendingText = draftPendingRef.current.text;
        if (draftTimerRef.current) {
          window.clearTimeout(draftTimerRef.current);
          draftTimerRef.current = null;
        }
        draftPendingRef.current = null;
        if (pendingText) {
          api.cacheSessionDraft(archivedSessionId, pendingText);
        }
      }
      if (!isPartnerTopicId(archivedSessionId)) { // An ended topic keeps its page, also the one he is looking at.
        showPageRequestRef.current += 1;
        setShowPageBusy(false);
        writeChatViewMode(archivedSessionId, 'chat');
      }
      sessionRowRefreshGateRef.current.invalidate();
      installServerSession((prev) => markSessionArchived(prev, archivedSessionId));
      void refreshSessionRow();
    },
    [api, refreshSessionRow, installServerSession],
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
      const held = messagesRef.current;
      const res = await api.listSessionMessages(sessionId, { limit: 50, tail: true, cache: false });
      const atRest = untilFirstWindowMayLand();
      if (atRest) await atRest;
      if (!claimTranscriptSnapshot()) return;
      // Only when the last one left out came: how the window on screen is counted, a read of the tail does not change.
      if (res.last_detail_at) noteDetail({ session_id: sessionId, created_at: res.last_detail_at });
      const fresh = res.messages.filter(isTranscriptMessage);
      setMessages((prev) => {
        // The tail endpoint includes the one active claimed projection, if any,
        // so every successful recovery read is authoritative for projection
        // replacement/removal even when turn.end was missed.
        const reconciled = reconcileWorkbenchClaimedDeliveries(prev, fresh, held);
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
  }, [api, sessionId, scheduleActivityRefresh, beginTranscriptSnapshotRead, noteDetail, untilFirstWindowMayLand]);

  // When `revise_latest` turns on while a Bot chat is already open, re-read its
  // tail in place so rows fetched while the switch was off pick up revision
  // metadata without remounting the shell or disturbing scroll/composer state.
  const prevReviseLatestRef = useRef(reviseLatestEnabled);
  useEffect(() => {
    const prev = prevReviseLatestRef.current;
    prevReviseLatestRef.current = reviseLatestEnabled;
    if (!prev && reviseLatestEnabled && botConversation && sessionId && !historicalWindowRef.current) {
      void reconcile({ force: true });
    }
  }, [botConversation, reconcile, reviseLatestEnabled, sessionId]);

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

  // What a read of the queue says, whoever asked. A waiting row it no longer lists was taken by a Turn: it stays
  // in its place (takenRows) until the transcript is read again. Compared with the last read itself, not with the
  // last render: two reads can land before one.
  const commitQueue = useCallback((queued: WorkbenchMessage[]) => {
    const taken = queueRowsRef.current.filter((row) => isWaitingRow(row) && !queued.some((item) => item.id === row.id));
    queueRowsRef.current = queued;
    setQueue(queued);
    if (taken.length === 0) return;
    const afterTranscriptRead = transcriptReadGenerationRef.current;
    setTakenRows((before) => [
      ...before.filter((entry) => !taken.some((row) => row.id === entry.row.id)),
      ...taken.map((row) => ({ row, afterTranscriptRead })),
    ]);
    void reconcile({ force: true });
  }, [reconcile]);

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
      commitQueue(queued);
      // A resent row stays hidden until a read no longer lists it: an older read that lands after its
      // dismissal still does, and must not bring it back.
      for (const id of [...resendingRef.current]) {
        if (!queued.some((row) => row.id === id)) resendingRef.current.delete(id);
      }
      setResendingIds(new Set(resendingRef.current));
      showQueuedSends(sessionId, queueRead, queued);
      return queued;
    } catch {
      /* leave the last-known queue; the next queue.updated refetches */
      return null;
    }
  }, [api, beginQueueSnapshotRead, capabilities.can_chat, commitQueue, sessionId, showQueuedSends]);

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
      const linkWindow = linkWindowRef.current;
      // The window this page was read for is no longer the one shown.
      const replaced = () => sessionId !== sessionIdRef.current
        || committedTranscriptReadGenerationRef.current !== generation
        || linkWindowRef.current !== linkWindow
        || isChatSnapshotPainted() !== painted;
      // Rows go in above the reader only while the transcript is at rest (the
      // Transcript's ``whenSettled``); the reads themselves never wait. Whatever
      // landed meanwhile still decides whether they go in at all.
      const settled = async () => {
        if (whenSettled) await whenSettled();
        return !replaced();
      };
      // Start the server page read immediately in parallel with IndexedDB and
      // momentum-settle waits when online (not reading from an offline painted
      // snapshot), so paging never pays a serial IDB + settle + network waterfall.
      type ServerPageResult =
        | { ok: true; value: Awaited<ReturnType<typeof api.listSessionMessages>> }
        | { ok: false; error: unknown };
      let noAnswer: (() => void) | null = null;
      const unanswered = new Promise<ServerPageResult>((resolve) => {
        noAnswer = () => resolve({ ok: false, error: new TypeError('No answer yet') });
      });
      const serverRead: Promise<ServerPageResult> | null = !painted
        ? api.listSessionMessages(sessionId, { limit: OLDER_PAGE_SIZE, beforeId: olderCursor, onUnanswered: () => noAnswer?.() }).then(
            (value) => ({ ok: true as const, value }),
            (error: unknown) => ({ ok: false as const, error }),
          )
        : null;
      const local = head && head.id === olderCursor ? await readLocalStoreOlder(sessionId, head, OLDER_PAGE_SIZE) : null;
      // Switched chats mid-read, or a live window landed while the store answered (the bootstrap after a reconnect).
      if (replaced()) return true;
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
      // Where the device has more, it goes on from there; otherwise the read waits for its answer.
      const deviceHasMore = saved.length > 0 || Boolean(local?.startReached || local?.moreStored);
      const serverResult = await (deviceHasMore ? Promise.race([serverRead, unanswered]) : serverRead);
      if (!serverResult.ok) {
        const error = serverResult.error;
        if (replaced()) return true;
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
      if (replaced()) return true;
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
        setMessages((prev) => fenceWindowAgainstHeld(prev, restored.messages));
        setOlderCursor(restored.nextBeforeId);
        setHistoricalWindow(restored.historicalWindow);
        noteServed(sessionId, restored);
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

  // "Hide details" was turned, here or on another device: the window is read again, counted the other way, where the
  // reader is. Asked before the switch is saved, the server still answers as before; the partners it then sends anew ask
  // once more.
  useEffect(() => {
    if (!sessionId || servedHidden === null || servedHidden === detailsHidden) return;
    const row = !historicalWindowRef.current && followingTailRef.current
      ? null : rowInView(transcriptScrollRef.current, messagesRef.current, detailsHidden);
    // What a form hangs on changes with the rows, so the requests are asked for once those are here.
    if (!row) {
      void reloadLatestMessages().then((read) => { if (read) void refreshVaultRequests(); });
      return;
    }
    let cancelled = false;
    const claimSnapshot = beginTranscriptSnapshotRead(sessionId);
    void api.listSessionMessages(sessionId, { aroundId: row.id, cache: false }).then((res) => {
      const rows = res.messages.filter(isTranscriptMessage);
      if (cancelled || rows.length === 0 || !claimSnapshot()) return;
      setMessages((prev) => fenceWindowAgainstHeld(prev, rows));
      setOlderCursor(res.next_before_id ?? null);
      setHistoricalWindow(Boolean(res.next_after_id));
      deepLinkWindowHandledRef.current = Boolean(res.next_after_id);
      noteServed(sessionId, res);
      void refreshVaultRequests();
      if (!row.held) setJumpTarget(row.id);
    }, () => undefined); // What is shown stays.
    return () => { cancelled = true; };
  }, [answers.bot, api, beginTranscriptSnapshotRead, detailsHidden, noteServed, refreshVaultRequests, reloadLatestMessages, servedHidden, sessionId]);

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
      // Fence stale callbacks from an earlier reader (e.g. a refused send
      // unwinding after revalidation confirmed a different person or home) so
      // they can never stamp text into the new reader's draft cache.
      if (isDocumentHomeMismatched()) return;
      const liveIdentity = getConfirmedHomeIdentity();
      if (
        liveIdentity
        && liveIdentity.homeMark !== LOCAL_HOME_MARK
        && readerPrincipal
        && (
          liveIdentity.principal !== readerPrincipal
          || (readerHomeMark && readerHomeMark !== LOCAL_HOME_MARK && liveIdentity.homeMark !== readerHomeMark)
        )
      ) {
        return;
      }
      if (isPendingTopicId(sessionId)) {
        const pending = readPendingTopic(sessionId);
        if (pending?.adopted && pending.session) {
          api.cacheSessionDraft(pending.session.id, text);
          void api.setSessionDraft(pending.session.id, text).catch(() => undefined);
          return;
        }
        updatePendingTopicDraft(sessionId, text);
        return;
      }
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
    [api, readerHomeMark, readerPrincipal, sessionId],
  );
  useLayoutEffect(() => {
    onDraftChangeRef.current = onDraftChange;
  });

  // Flush a still-pending draft for the session we're leaving, so switching
  // chats within the debounce window doesn't drop it (Codex P2). Runs on
  // sessionId change + unmount. Archive paths clear ``draftPendingRef`` before
  // leaving or flipping read-only, so pre-archive text is never flushed.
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
    /** What stands in the box again, and which choice of a quote stood with it then. */
    sends: Map<string, { send: UnacknowledgedSend; choice: number | null }>;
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
    if (!sessionId || hydratedTranscriptSessionId !== sessionId || !canSend) return;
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
      for (const [clientId, { send, choice }] of pass.sends) {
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
        // With another quote it is another message by now, and all of it stays.
        const asSent = choice === sessionDraftQuotes.choice(sessionId);
        if (!asSent || !composerRef.current.withdrawUnsent(send)) continue;
        passages.sent(sessionId, send.passages ?? []);
        if (send.quote) setDraftQuote(null);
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
          if (send.homeMark !== undefined) {
            // Marked send: must match BOTH this home and this person; never delete another home's send.
            if (readerHomeMark && send.homeMark === readerHomeMark && send.principal === principal) return true;
            if (readerHomeMark && send.homeMark === readerHomeMark && send.principal !== principal) {
              forgetUnacknowledgedSend(sessionId, send.clientId);
            }
            return false;
          }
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
            api.listSessionMessages(sessionId, { tail: true, limit: OLDER_PAGE_SIZE, cache: false, quiet: true }),
            api.listSessionQueue(sessionId, { cache: false, quiet: true }),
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
            const older = await api.listSessionMessages(sessionId, { beforeId: cursor, limit: OLDER_PAGE_SIZE, cache: false, quiet: true });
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
          for (const passage of stored.passages ?? []) passages.add(sessionId, passage);
          if (stored.quote && !sessionDraftQuotes.get(sessionId)) setDraftQuote(stored.quote);
          const itsQuote = sameQuote(sessionDraftQuotes.target(sessionId), stored.quote ? quoteToSend(stored.quote) : null);
          current.sends.set(stored.clientId, { send: stored, choice: itsQuote ? sessionDraftQuotes.choice(sessionId) : null });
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
  }, [sessionId, hydratedTranscriptSessionId, canSend, messages, queue, readerPrincipal, readerProvisional, restoreRetry, api, setDraftQuote]);

  // Which stay in which chat this is: a send whose stay is over has lost the input box it came from.
  const stayRef = useRef(0);
  useLayoutEffect(() => () => { stayRef.current += 1; }, [sessionId]);

  // One refused while he was typing the next: whichever page has the chat open now looks again,
  // also when he left it and came back before the answer.
  useEffect(() => {
    if (!sessionId) return undefined;
    let timer: number | undefined;
    const stop = onSendReleased(sessionId, () => {
      const look = () => {
        window.clearTimeout(timer);
        const pass = restorePassRef.current;
        if (pass?.sessionId === sessionId) {
          if (pass.running) {
            timer = window.setTimeout(look, RESTORE_RETRY_MS);
            return;
          }
          pass.retry = true;
        }
        setRestoreRetry((n) => n + 1);
      };
      look();
    });
    return () => {
      window.clearTimeout(timer);
      stop();
    };
  }, [sessionId]);

  // The fire-and-forget turn survives browser disconnects, so a freshly loaded /
  // reconnected page asks the controller whether a turn is still in flight and
  // restores the working/Stop state to match (Codex P2). Authoritative in BOTH
  // directions: sets Stop when a turn is live, and clears a stale Stop (a
  // ``turn.end`` we missed while the socket was down) when the controller reports
  // idle — guarded so it can't drop a turn that's genuinely starting.
  const syncTurnState = useCallback(async () => {
    if (!sessionId || isPendingTopicId(sessionId)) return;
    const retryOnFailure = graceRetryAllowedRef.current;
    graceRetryAllowedRef.current = false;
    const epochAtRequest = turnEpochRef.current;
    const request = ++turnStateRequestRef.current;
    const retryGraceOnce = () => {
      if (!retryOnFailure || !workingRef.current || graceResyncRef.current !== null) return;
      if (sessionId !== sessionIdRef.current || turnEpochRef.current !== epochAtRequest || request !== turnStateRequestRef.current) return;
      graceResyncRef.current = window.setTimeout(() => { graceResyncRef.current = null; syncTurnStateRef.current?.(); }, WORKING_SETTLE_GRACE_MS);
    };
    try {
      const res = await api.getTurnState(sessionId, { handleError: false });
      if (sessionId !== sessionIdRef.current
        || turnEpochRef.current !== epochAtRequest
        || request !== turnStateRequestRef.current) return;
      if (res.foreground === 'unknown') { retryGraceOnce(); return; }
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
      if (!workingRef.current || sinceSet > WORKING_SETTLE_GRACE_MS) {
        clearGraceResync();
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
        // Idle INSIDE the grace while working is still true: either the
        // registration gap (don't clear) or a quick turn that already finished
        // and whose turn.end we missed (a backgrounded tab). Re-check once the
        // grace expires so the latter clears instead of waiting out the next
        // reconcile poll. One pending retry at a time.
        graceResyncRef.current = window.setTimeout(() => {
          graceResyncRef.current = null;
          graceRetryAllowedRef.current = true;
          syncTurnStateRef.current?.();
        }, WORKING_SETTLE_GRACE_MS - sinceSet + 50);
      }
    } catch {
      retryGraceOnce();
    }
  }, [api, sessionId, markWorking, clearGraceResync, dispatchLive, scheduleActivityRefresh, refreshSessionRow]);

  // Keep a ref to the latest syncTurnState so the grace-resync timer can call the
  // current closure without baking it into a dependency cycle.
  useEffect(() => {
    syncTurnStateRef.current = syncTurnState;
  }, [syncTurnState]);

  const refresh = useCallback(async () => {
    if (!sessionId || isPendingTopicId(sessionId)) return;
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
    let answered = false;
    const readSavedChat = (unanswered = false) => {
      setOfflineSessionId(sessionId, unanswered);
      if (workingSeededRef.current) {
        workingSeededRef.current = false;
        workingRef.current = false;
        setWorking(false);
      }
      if (unanswered) setLoading(false);
    };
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
      toldOfOthersRef.current.clear();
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
      const bootstrap = await api.getSessionBootstrap(sessionId, {
        onUnanswered: () => void (async () => {
          if (!isSavedChatPainted()) await whenChatSnapshotRead();
          if (!answered && requestIsCurrent() && isSavedChatPainted()) readSavedChat(true);
        })(),
      });
      answered = true;
      const atRest = untilFirstWindowMayLand();
      if (atRest) await atRest;
      // Drop a response if the user switched chats or a newer bootstrap for
      // this route began while it was in flight.
      if (!requestIsCurrent()) return;
      // A write still in flight for this session outranks the row the bootstrap
      // answers with: opening this chat again is not a reason to show the route the
      // user has already clicked past. ``installServerSession`` re-applies it.
      const bootstrapRow = bootstrap.session;
      const overtaken = Boolean(
        bootstrapRow?.person_id && (
          toldOfOthersRef.current.has(bootstrapRow.person_id)
          || (isBotSessionId(bootstrapRow.person_id) && toldOfOthersRef.current.has('*'))
        ),
      );
      if (overtaken) turnEpochRef.current += 1;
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
      setCachedBootstrapConfig(bootstrap.config ?? null);
      if (bootstrap.restore_points) {
        setRestorePointsStatus({
          enabled: bootstrap.restore_points.enabled === true,
          return_available: bootstrap.restore_points.return_available === true,
        });
      }
      if (bootstrap.context_rewrite) {
        setContextRewriteEnabled(bootstrap.context_rewrite.enabled === true);
      }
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
        noteServed(sessionId, bootstrap);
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
        commitQueue(bootstrap.queued ?? []);
        showQueuedSends(sessionId, queueRead, bootstrap.queued ?? []);
      }
      setInitialDraftEntry({ sessionId, text: bootstrap.draft?.text ?? '' });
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
      if (overtaken) {
        sessionRowRefreshGateRef.current.invalidate();
        void refreshSessionRow();
        void syncTurnState();
        void refreshQueue();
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
      answered = true;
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
          readSavedChat();
        } else {
          // Gone: the page says so in its own words, not by the code of the answer.
          setError((err as { status?: unknown } | null)?.status === 404 ? null : errorMessage(err) ?? String(err));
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
  }, [api, sessionId, markWorking, scheduleActivityRefresh, refreshSessionRow, syncTurnState, refreshQueue, beginTranscriptSnapshotRead, beginQueueSnapshotRead, installServerSession, beginChatSnapshotBootstrap, commitQueue, showQueuedSends, isSavedChatPainted, whenChatSnapshotRead, setOfflineSessionId, setCachedBootstrapConfig]);
  const { migrating: serviceMigrating } = useServiceReadiness();
  const wasMigratingRef = useRef(serviceMigrating);
  useEffect(() => {
    const finished = wasMigratingRef.current && !serviceMigrating;
    wasMigratingRef.current = serviceMigrating;
    if (finished && sessionId && (offlineSessionIdRef.current === sessionId || failedBootstrapSessionId === sessionId)) {
      retryBootstrapRef.current();
    }
  }, [serviceMigrating, sessionId, failedBootstrapSessionId]);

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
    liveRevisionsRef.current.clear();
    pendingUnheldRevisionsRef.current.clear();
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
    queueRowsRef.current = [];
    setQueue([]);
    setTakenRows([]);
    setSendingQueueNow(false);
    const adoptedSession = sessionId && !isPendingTopicId(sessionId) ? peekAdoptedSession(sessionId) : null;
    if (!adoptedSession) {
      setInitialDraftEntry({ sessionId: sessionId ?? null, text: sessionId ? api.getCachedSessionDraft(sessionId) : null });
    }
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
    clearGraceResync();
    if (sessionId && isPendingTopicId(sessionId)) {
      const pending = readPendingTopic(sessionId);
      setInitialDraftEntry({ sessionId, text: pending?.initialDraft ?? null });
      return;
    }
    if (adoptedSession) {
      installServerSession(adoptedSession);
      setSessionCanChat(canChatRef.current);
      setHydratedTranscriptSessionId(adoptedSession.id);
      clearAdoptedSession(adoptedSession.id);
      return;
    }
    paintKnownChatSnapshot();
  }, [api, canChatRef, installServerSession, sessionId, applyLocalSession, clearGraceResync, dispatchLive, paintKnownChatSnapshot]);

  // Populate the Agent catalog immediately on a cold pending temporary-Agent topic so the
  // default model shows on frame 0 before bootstrap runs; surface a retry alert on failure.
  useEffect(() => {
    if (!isPendingCreate || pendingTopic?.partner || agents.length > 0) return;
    let cancelled = false;
    void api.listVibeAgents().then((res) => {
      if (cancelled) return;
      setPendingAgentsLoading(false);
      setPendingAgentsError(false);
      if (Array.isArray(res?.agents)) setAgents(res.agents);
      if (typeof res?.default_agent_name === 'string' || res?.default_agent_name === null) {
        setDefaultAgentName(res.default_agent_name ?? null);
      }
    }).catch(() => {
      if (cancelled) return;
      setPendingAgentsLoading(false);
      setPendingAgentsError(true);
    });
    return () => { cancelled = true; };
  }, [agents.length, api, isPendingCreate, pendingAgentsRetryTick, pendingTopic?.partner]);

  // Adopt the server-created session seamlessly without remounting Composer.
  useEffect(() => {
    if (
      !isPendingCreate
      || !sessionId
      || !pendingTopic
      || pendingTopic.status !== 'resolved'
      || !pendingTopic.session
      || pendingTopic.adopted
      || pendingTopic.sending
    ) {
      return;
    }
    const created = pendingTopic.session;
    const typed = composerRef.current?.readText() ?? pendingTopic.draftText;
    if (typed.trim().length > 0) {
      api.cacheSessionDraft(created.id, typed);
    }
    const pendingPatch = buildPendingUpdatePayload(pendingTopic);
    if (Object.keys(pendingPatch).length > 0) {
      editedSessionIdRef.current = created.id;
      pendingAdoptedPatchRef.current = { sessionId: created.id, changes: pendingPatch };
    }
    markPendingTopicAdopted(sessionId);
    if (mountedRef.current && sessionIdRef.current === sessionId) {
      navigate(`/chat/${encodeURIComponent(created.id)}`, { replace: true, viewTransition: false });
    }
  }, [
    api,
    isPendingCreate,
    navigate,
    pendingStoreVersion,
    pendingTopic,
    pendingTopic?.adopted,
    pendingTopic?.sending,
    pendingTopic?.session,
    pendingTopic?.status,
    sessionId,
  ]);

  const carriedCancelRef = useRef<(() => void) | null>(null);
  const claimCarriedKeyboard = useCallback(() => {
    const composer = composerRef.current;
    if (!composer || !canSend) return;
    const hadCarrier = isKeyboardCarried();
    carriedCancelRef.current?.();
    carriedCancelRef.current = null;
    const result = takeCarriedKeyboard((text) => {
      carriedCancelRef.current = null;
      composerRef.current?.receiveCarriedText(text);
    }, { targetKey: composerKey });
    if (result.cancel) carriedCancelRef.current = result.cancel;
    else if (hadCarrier && !result.taken && !isTouchCapableDevice()) composer.focusInput();
  }, [canSend, composerKey]);

  useEffect(() => () => { carriedCancelRef.current?.(); carriedCancelRef.current = null; }, [composerKey]);

  const prevCarriedLocationKeyRef = useRef(location.key);
  useEffect(() => {
    const navigated = prevCarriedLocationKeyRef.current !== location.key;
    prevCarriedLocationKeyRef.current = location.key;
    if (!isKeyboardCarried() || (!navigated && !isPendingCreate)) return;
    if (navigated) abandonCarriedKeyboard({ onlyIfOtherThan: composerKey });
    if (!isKeyboardCarried()) return;
    if (partnerGone || !canSend) { abandonCarriedKeyboard(); return; }
    if (!carriedCancelRef.current && composerRef.current?.isInputReady()) {
      claimCarriedKeyboard();
    }
  }, [canSend, claimCarriedKeyboard, composerKey, isPendingCreate, location.key, partnerGone]);

  useEffect(() => clearGraceResync, [clearGraceResync]);

  // Persistent per-session subscription: append every transcript-visible
  // ``message.new`` for THIS session for as long as the page is open. An agent
  // ``result`` ends the working state (the turn produced its reply). Harness
  // turns (scheduled / watch) flow through here too — their prompt + reply both
  // appear without the user having sent anything.
  const archivedRestore = useArchivedSessionRestore({
    sessionId,
    session,
    isArchived: readOnlyReason === 'archived',
    canChat,
    locationState: location.state,
    onRestored: (restored) => {
      cancelPendingDraftSave(restored.id);
      const retainedDraft = api.getCachedSessionDraft(restored.id) ?? '';
      setInitialDraftEntry({ sessionId: restored.id, text: retainedDraft });
      setError(null);
      sessionRowRefreshGateRef.current.invalidate();
      installServerSession(restored);
      if (retainedDraft && canChat) {
        void api.setSessionDraft(restored.id, retainedDraft);
      }
      void refreshQueue();
      void syncTurnState();
    },
    onError: (message) => {
      if (endedTopicRef.current) showToast(message, 'error');
    },
  });

  const hasSessionId = Boolean(sessionId);
  const workbenchEventsCallbacksRef = useLatestRef({
    appendMessage,
    detailsHidden,
    reconcile,
    refresh,
    refreshQueue,
    syncTurnState,
    refreshSessionRow,
    markWorking,
    clearGraceResync,
    goBack,
    cancelPendingDraftSave,
    markRestoreUnfinishedSettled: archivedRestore.markUnfinishedSettled,
    clearRestoreForSession: archivedRestore.clearForSession,
    ingestActivityRow,
    scheduleActivityRefresh,
    dispatchLive,
    probeShowPageAccess,
    installServerSession,
    reviseLatestEnabled,
    visitRevisions,
    chatSurfaceVisible,
    canChat,
    hasLeftoverHold: Boolean(runtimeState.leftover_since),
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
      void cb.syncTurnState();
      void cb.refreshSessionRow();
    };
    const isOurs = (id: string) => {
      if (id === personIdRef.current) return true;
      toldOfOthersRef.current.add(id);
      return false;
    };
    const disconnect = api.connectWorkbenchEvents({
      onMessageUpdated: (msg) => {
        if (msg.session_id !== sessionIdRef.current) return;
        const cb = workbenchEventsCallbacksRef.current;
        const held = messagesRef.current.find((row) => row.id === msg.id);
        if (!held) {
          recordPendingUnheldRevision(pendingUnheldRevisionsRef.current, msg);
        } else if (cb.reviseLatestEnabled) {
          const nextRev = revisionOf(msg);
          const heldRev = revisionOf(held);
          if (nextRev !== null && nextRev > 1 && (heldRev === null || nextRev > heldRev)) {
            liveRevisionsRef.current.set(msg.id, nextRev);
            if (msg.withdrawn !== true) {
              const scroller = transcriptScrollRef.current;
              const rowEl =
                cb.chatSurfaceVisible && scroller
                  ? scroller.querySelector(`[data-message-id="${CSS.escape(msg.id)}"]`)
                  : null;
              // Withdrawn rows render head-only with no bubble; fall back to the
              // row itself so a restore after withdrawal counts as watched.
              const target = rowEl?.querySelector('[data-message-bubble]') ?? rowEl;
              if (isElementPartlyInScrollViewport(target, scroller)) {
                if (cb.visitRevisions.noteWatchedLand(msg.id, nextRev)) {
                  scheduleSeenRevisionsFlushRef.current();
                }
              }
            }
          }
        }
        // An action-state update is not another terminal event, unread message,
        // or reason to leave the reader's historical window.
        setMessages((current) => applyMessageUpdate(current, msg, historicalWindowRef.current));
        // A read that began before the row was taken away may still land with it. And a sign on a message this
        // page does not hold yet (the answer to its send is on the way) is read with it.
        if (msg.removed || (msg.seen_at && !held && !historicalWindowRef.current)) void cb.reconcile({ force: true });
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
        // Not drawn here, so not held either: the window is counted in what he sees, like the server's pages.
        if (cb.detailsHidden && isDetailMessage(msg)) {
          noteDetail(msg);
          return;
        }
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
        if (isOurs(data.session_id)) {
          const cb = workbenchEventsCallbacksRef.current;
          setRuntimeState((current) => ({ ...current, in_flight: true, foreground: 'running', model_recovery: [], leftover_since: undefined }));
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
        if (isOurs(data.session_id)) {
          const cb = workbenchEventsCallbacksRef.current;
          cb.clearGraceResync();
          turnEpochRef.current += 1;
          activityForegroundRef.current = 'idle';
          setRuntimeState((current) => ({ ...current, in_flight: false, foreground: 'idle', model_recovery: [], leftover_since: undefined }));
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
          if (sessionStatusRef.current === 'archived' && sessionIdRef.current) {
            cb.markRestoreUnfinishedSettled(sessionIdRef.current);
          }
          void cb.refreshSessionRow();
          void cb.syncTurnState();
          void cb.reconcile({ force: true });
        }
      },
      onQueueUpdated: (data) => {
        // The send-while-busy queue changed (enqueue / flush / per-item delete),
        // or a pre-restart writer hold (`leftover_since`) changed without a turn.end.
        if (data.session_id === sessionIdRef.current || isOurs(data.session_id)) {
          const cb = workbenchEventsCallbacksRef.current;
          void cb.refreshQueue();
          if (cb.hasLeftoverHold || workingRef.current) void cb.syncTurnState();
        }
      },
      onSessionActivity: (data) => {
        const cb = workbenchEventsCallbacksRef.current;
        if (data.event === 'model_recovery' && isOurs(data.session_id)) {
          void cb.syncTurnState();
          return;
        }
        if (data.session_id === sessionIdRef.current && data.event === 'archived') {
          // Stay on the chat when it is archived so the reader can keep reading
          // or bring it back; preserve any unsent draft locally in this browser
          // and stop the debounced PUT /draft (on an archived chat the server
          // answers 200 with a blank draft, which would otherwise drop or stall).
          if (draftPendingRef.current?.sessionId === data.session_id && draftPendingRef.current.text) {
            api.cacheSessionDraft(data.session_id, draftPendingRef.current.text);
          }
          cb.cancelPendingDraftSave(data.session_id);
          if (!isPartnerTopicId(data.session_id)) {
            showPageRequestRef.current += 1;
            setShowPageBusy(false);
            writeChatViewMode(data.session_id, 'chat');
          }
          sessionRowRefreshGateRef.current.invalidate();
          cb.installServerSession((prev) => markSessionArchived(prev, data.session_id));
          void cb.refreshSessionRow();
          return;
        }
        if (data.session_id === sessionIdRef.current && data.event === 'restored') {
          const wasArchived = sessionStatusRef.current === 'archived';
          cb.clearRestoreForSession(data.session_id);
          setError(null);
          sessionRowRefreshGateRef.current.invalidate();
          cb.installServerSession((prev) => markSessionRestored(prev, data.session_id, data));
          if (wasArchived) {
            cb.cancelPendingDraftSave(data.session_id);
            const retainedDraft = api.getCachedSessionDraft(data.session_id) ?? '';
            setInitialDraftEntry({ sessionId: data.session_id, text: retainedDraft });
            if (cb.canChat) {
              void api
                .getSessionDraft(data.session_id)
                .then((draft) => {
                  if (sessionIdRef.current === data.session_id && draft?.text) {
                    setInitialDraftEntry({ sessionId: data.session_id, text: draft.text });
                  }
                })
                .catch(() => undefined);
            }
            void cb.refreshQueue();
            void cb.syncTurnState();
          }
          void cb.refreshSessionRow();
          return;
        }
        // A rename or route/speed change broadcasts session.activity "updated";
        // keep this chat's header and picker in sync without a reload. Match the
        // CURRENT route via sessionIdRef like the handlers above.
        if (data.session_id !== sessionIdRef.current && data.session_id !== personIdRef.current) return;
        if (data.event !== 'updated') return;
        sessionRowRefreshGateRef.current.invalidate();
        if (data.session_id === sessionIdRef.current && Object.prototype.hasOwnProperty.call(data, 'title')) {
          const nextTitle = data.title ?? null;
          cb.installServerSession((prev) => {
            if (!prev || prev.id !== data.session_id || prev.title === nextTitle) return prev;
            return { ...prev, title: nextTitle };
          });
        }
        // The activity event carries only a partial Session projection. Re-read
        // the complete committed row after invalidation so model, effort, speed,
        // native bind, and title all converge.
        void cb.refreshSessionRow();
      },
      // A socket that was down missed whatever happened while it was. This
      // covers every way a stream can break, including a mobile tab suspended
      // without a clean reconnect: ApiContext recycles a stream that cannot
      // prove it survived, so the recovery arrives here (Codex P2). A stream
      // that did prove it fires nothing — it already delivered them.
      onConnected: catchUpAfterGap,
      onBotsChanged: ({ handle, order_only }) => {
        if (order_only) return;
        const currentSessionId = sessionIdRef.current;
        if (!currentSessionId) return;
        if (offlineSessionIdRef.current === currentSessionId) return;
        const botSid = handle ? (botForHandleRef.current(handle)?.session_id ?? botSessionIdForHandle(handle)) : null;
        const personId = personIdRef.current;
        const isCurrentPartner =
          (botSid !== null && (personId === botSid || currentSessionId === botSid))
          || (mainChatRef.current && (!handle || !botForHandleRef.current(handle)));
        if (!personId || (!isBotSessionId(personId) && !isCurrentPartner)) {
          toldOfOthersRef.current.add(botSid ?? '*');
          return;
        }
        if (handle && !isCurrentPartner && personId !== botSid) return;
        sessionRowRefreshGateRef.current.invalidate();
        void workbenchEventsCallbacksRef.current.refreshSessionRow();
        void workbenchEventsCallbacksRef.current.reconcile();
      },
      onProjectsChanged: () => {
        const currentSessionId = sessionIdRef.current;
        if (!currentSessionId) return;
        if (offlineSessionIdRef.current === currentSessionId) return;
        if (!archivedPartnerTopicRef.current) return;
        sessionRowRefreshGateRef.current.invalidate();
        void workbenchEventsCallbacksRef.current.refreshSessionRow();
      },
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
          if (!nativeDirectPageHidden()) void workbenchEventsCallbacksRef.current.syncTurnState();
        }
      },
      onError: () => {
        // ApiContext owns the explicit retry loop; keep the page usable while
        // the turn-state fallback below reconciles durable activity data.
      },
    });
    return disconnect;
  }, [api, hasSessionId, workbenchEventsCallbacksRef, sessionStatusRef]);

  useEffect(() => {
    setRuntimeState((current) => (
      current.pending_input_count === heldQueue.length
        ? current
        : { ...current, pending_input_count: heldQueue.length }
    ));
  }, [heldQueue.length]);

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
      void syncTurnState();
    }, hasBackgroundState || needsStreamFallback ? ACTIVITY_RECONCILE_INTERVAL_MS : WORKING_RECONCILE_INTERVAL_MS);
    return () => window.clearInterval(interval);
  }, [working, runtimeState.background_activities.length, runtimeState.pending_activity_output_count, runtimeState.connection, eventStreamConnected, syncTurnState]);

  const sendMessage = useCallback(
    async (
      text: string,
      attachments?: ComposerAttachment[],
      metadata?: Record<string, unknown>,
      references?: MentionReference[],
      { fromComposer = false, onAccepted, keepDraft = false, clientId: fixedClientId, quote = null, inside = [] }: {
        fromComposer?: boolean;
        quote?: MessageQuote | null;
        inside?: QuotedPassage[];
        onAccepted?: () => void;
        keepDraft?: boolean;
        clientId?: string;
      } = {},
    ) => {
      if (!canSend) return false;
      // NB: no ``working`` guard — sending WHILE a turn runs is the queue
      // feature; the backend enqueues it (202) instead of refusing.
      const ready = (attachments ?? []).filter((a) => a.status === 'ready');
      if (!sessionId || (!text.trim() && ready.length === 0)) return;
      editedSessionIdRef.current = sessionId;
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
      // Held-revision witness: quick-reply taps, hold-to-talk presses, and kept
      // voice sends carry explicit `metadata.held_revision` captured when the
      // user began to answer (voice sends without one — e.g. nothing captured
      // at press — omit it and never fall back to newest at send time); typed
      // composer sends read the newest Bot message held at this click. Omitted
      // when `revise_latest` is off, in a historical window, or when that row
      // carries no revision.
      let heldRevision: HeldRevision | null = null;
      if (reviseLatestEnabled) {
        const explicitHeld = parseHeldRevision(metadata?.held_revision);
        if (explicitHeld) {
          heldRevision = explicitHeld;
        } else if (fromComposer && !metadata?.quick_reply_for && metadata?.input !== 'voice') {
          heldRevision = latestHeldBotRevision(messagesRef.current, {
            reviseLatestEnabled: true,
            historicalWindow: historicalWindowRef.current,
          });
        }
      }
      // When the last answer left open whether the server holds these very words, this is the same
      // message, and the server, which knows its id, does not take it a second time. Not once it has
      // been answered, nor long after: then he says it again.
      // An explicit resend (Send again on an unsent/unconfirmed row) carries a stable id derived
      // from that row so two presses or two pages share one server delivery identity without
      // consuming any unrelated uncertain composer send.
      const metadataClientId = typeof metadata?.client_message_id === 'string' && metadata.client_message_id
        ? metadata.client_message_id
        : undefined;
      const sameSend = JSON.stringify([sessionId, text, content ?? null, metadata?.quick_reply_for ?? null, metadata?.input ?? null, heldRevision, quote && quoteToSend(quote)]);
      const uncertain = fixedClientId || metadataClientId ? undefined : uncertainSendsRef.current.get(sessionId);
      if (!fixedClientId && !metadataClientId) uncertainSendsRef.current.delete(sessionId);
      // Taken together with others that waited, it stands in a row that carries only the first one's id.
      const heldAt = uncertain ? messagesRef.current.findIndex((row) => clientMessageIdOf(row) === uncertain.clientId
        || (text !== '' && row.author === 'user' && !uncertain.known.has(row.id) && `\n${row.text ?? ''}\n`.includes(`\n${text}\n`))) : -1;
      const answered = heldAt >= 0 && messagesRef.current.slice(heldAt + 1).some((row) => row.author === 'agent');
      const refused = queueRowsRef.current.some((row) => isUnconfirmedRow(row) && clientMessageIdOf(row) === uncertain?.clientId);
      const clientId = fixedClientId ?? metadataClientId ?? (
        uncertain?.same === sameSend && !answered && !refused && Date.now() - uncertain.at <= SAME_SEND_MS
          ? uncertain.clientId
          : newClientMessageId()
      );
      // Where nobody gives a reason a person could read. The card of a spoken message says it itself, and only what
      // came from the input box goes back there.
      const unsent = metadata?.input === 'voice' ? null : t(fromComposer ? 'chat.compose.sendFailed' : 'chat.queue.sendFailed');
      const baseMetadata = metadata
        ? Object.fromEntries(Object.entries(metadata).filter(([key]) => key !== 'held_revision' && key !== 'held_revisions'))
        : undefined;
      const heldAtPress = (metadata?.held_revisions as HeldRevision[] | undefined) ?? [];
      const held = !reviseLatestEnabled ? [] : metadata?.input === 'voice' ? heldAtPress
        : historicalWindowRef.current ? [] : otherHeldRevisions(messagesRef.current, heldRevision);
      const sentMetadata = {
        ...baseMetadata,
        ...(heldRevision ? { held_revision: heldRevision } : {}),
        ...(held.length > 0 ? { held_revisions: held } : {}),
        ...clientMessageMetadata(clientId),
      };
      const known = new Set(messagesRef.current.map((row) => row.id));
      const sentAt = new Date().toISOString();
      // A button quotes the message it stands on. The instance makes that quote; here it is only drawn from the start.
      const pressedOn = metadata?.quick_reply_for ? messagesRef.current.find((row) => row.id === metadata.quick_reply_for) : undefined;
      const drawnQuote = pressedOn ? quoteOf(pressedOn) : quote;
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
          ...(quote ? { quote } : {}),
          ...(inside.length ? { passages: [...inside] } : {}),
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
      //    Any Session does the same while the steer setting is on.
      //  * Otherwise, sent while a turn is known to run, the server queues it
      //    (the controller starts a turn or queues the input, atomically), so it
      //    goes straight to the queue strip; known idle, to the transcript.
      //  * While the turn state is not known yet (a chat just opened: only the
      //    list's seed, or nothing), any guess can be wrong, so the row waits as
      //    a neutral sending line by the composer until the answer places it.
      // A turn ending in the same instant is the one remaining misprediction.
      const turnStateKnown = turnKnownRef.current && !workingSeededRef.current;
      const place: PendingSendPlace = metadata?.quick_reply_for || botConversation || steerSetting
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
        ...(drawnQuote ? { quote: drawnQuote } : {}),
        ...(inside.length ? { passages: placed(text, inside) } : {}),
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
      const wasWorking = workingRef.current;
      markWorking();
      const turnEpochAtSend = turnEpochRef.current;
      setError(null);
      // He has begun another message since: the refused one stays on the device, and the check for unsent ones
      // puts it under his new words. Asked before the draft is recovered, which writes the same place.
      let kept = false;
      // The box was emptied before this send, so what the draft holds now was begun since. And he may have left the
      // chat and be in it again: its box is another one then, and has nothing of this message.
      const stay = stayRef.current;
      const keepUnderNewWords = () => {
        const begun = (api.getCachedSessionDraft(sessionId) ?? '').trim();
        const wanted = begun ? begun !== text.trim() : stay !== stayRef.current && isChatOpen(sessionId);
        if (!keepUntilAnswered || !wanted) return;
        kept = releaseSend(sessionId, clientId);
      };
      try {
        // Plain (non-streaming) POST: the turn runs fire-and-forget on the
        // controller and its reply arrives over the persistent ``message.new``
        // stream — we don't hold the response open. ``apiFetch`` attaches the
        // CSRF token that ``protect_mutating_ui_requests`` requires under
        // remote-access mode (raw ``fetch`` would 403).
        const requestBody = {
          text,
          ...(content ? { content } : {}),
          ...(quote ? { quote: quoteToSend(quote) } : {}),
          ...(inside.length ? { passages: inside } : {}),
          metadata: sentMetadata,
          // Not the composer's submit: what the person is typing there stays saved.
          ...(keepDraft ? { keep_draft: true } : {}),
        };
        // This POST does not wait for the header's route writes, so a prompt sent
        // in the same breath as a model pick can be admitted on the route the row
        // still holds. The client cannot close that window: routing a turn and
        // sending it are separate requests (``POST /messages`` accepts text,
        // content and metadata only), so gating the send would trade the gap for
        // the very latency this optimistic path removes — a slow PATCH would make
        // Enter feel dead. Atomic admission belongs to the server.
        const sendOpts = {
          capturedOrigin: readerHomeMark && readerPrincipal
            ? { homeMark: readerHomeMark, principal: readerPrincipal }
            : undefined,
          fallbackOwnerKey: readerPrincipal ?? getLocalSnapshotPrincipal(),
        };
        const preserveRefusedSendForReaderSwitch = (): 'kept' => {
          if (keepUntilAnswered) {
            const liveNow = getConfirmedHomeIdentity();
            const originHomeMark =
              (readerHomeMark && readerHomeMark !== LOCAL_HOME_MARK ? readerHomeMark : null)
              ?? readDocumentHomeMark()
              ?? (liveNow && liveNow.homeMark !== LOCAL_HOME_MARK ? liveNow.homeMark : null);
            // Always persist an explicitly marked `preservedRefusal` record under
            // the originating reader when remote so Bob's `keepOnly()` cannot
            // delete Alice's ordinary recovery record after a pre-send or
            // fetch-boundary 409 origin refusal.
            if (originHomeMark && readerPrincipal) {
              kept = rememberSendForScope(
                {
                  sessionId,
                  clientId,
                  text,
                  ...(quote ? { quote } : {}),
                  ...(inside.length ? { passages: [...inside] } : {}),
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
                },
                { homeMark: originHomeMark, principal: readerPrincipal },
              ) || releaseSend(sessionId, clientId);
            } else {
              kept = releaseSend(sessionId, clientId);
            }
          }
          if (sessionId === sessionIdRef.current && !wasWorking && turnEpochAtSend === turnEpochRef.current) {
            setWorking(false);
          }
          return 'kept';
        };
        const send = needsHomeRevalidationWait()
          ? await prepareWorkSendOrigin(sendOpts)
          : resolveWorkSendOriginSync(sendOpts);
        if (!send.allowed) {
          const liveNow = getConfirmedHomeIdentity();
          const readerOrHomeChanged = isDocumentHomeMismatched() || Boolean(
            liveNow
            && (
              (send.origin && !sameHomeIdentity(send.origin, liveNow))
              || (readerPrincipal && liveNow.homeMark !== LOCAL_HOME_MARK && liveNow.principal !== readerPrincipal)
            ),
          );
          if (readerOrHomeChanged) {
            return preserveRefusedSendForReaderSwitch();
          }
        }
        const response = send.allowed
          ? await apiFetch(`/api/sessions/${encodeURIComponent(sessionId)}/messages`, {
              method: 'POST',
              headers: {
                'Content-Type': 'application/json',
                ...send.headers,
              },
              body: JSON.stringify(requestBody),
            })
          : new Response(JSON.stringify({ ok: false, code: 'origin_mismatch' }), {
              status: 409,
              headers: { 'Content-Type': 'application/json' },
            });
        const body = await response.json().catch(() => null);
        if (response.status === 409 && body?.code === 'origin_mismatch') {
          return preserveRefusedSendForReaderSwitch();
        }
        if (isSessionArchivedConflict(response.status, body)) {
          noteCertainSendRefusal(clientId);
          cancelPendingDraftSave(sessionId);
          const isVoice = metadata?.input === 'voice';
          // Archive is reversible: keep the user's unsent text in this browser's
          // local draft cache so it stands in the input after Bring back, without
          // overwriting a follow-up draft typed while the send was out (keep A
          // then B) or touching the draft on keepDraft / quick replies / voice
          // takes (voice takes stay in voiceTakeStore and are offered again).
          if (!keepDraft && !metadata?.quick_reply_for && !isVoice && text) {
            const typedSince = (api.getCachedSessionDraft(sessionId) ?? '').trim();
            const combined =
              typedSince && typedSince !== text.trim() ? `${text}\n${typedSince}` : text;
            api.cacheSessionDraft(sessionId, combined);
          }
          api.convergeSessionArchived(sessionId);
          if (sessionId === sessionIdRef.current) {
            setWorking(false);
            // A topic takes his words unless its Project is archived.
            setError(t(isPartnerTopicId(sessionId) ? 'chat.archived.projectArchivedUnnamed' : 'chat.archived.sendBlocked'));
          }
          return false;
        }
        if (!response.ok) {
          // A stale tab clicked Send again on an unsent row, OR a kept voice card replayed a
          // client_message_id whose Delivery already landed and later retired (e.g. unconfirmed
          // in `<UnconfirmedRows>` or stopped): treat as already handled and resync the queue so
          // the card retires instead of clearing the id and sending a duplicate.
          if ((fixedClientId || metadataClientId) && body?.duplicate === true && body?.state === 'retired') {
            onAccepted?.();
            if (sessionId === sessionIdRef.current) {
              void syncTurnStateRef.current?.();
              void refreshQueue();
              if (!wasWorking && turnEpochAtSend === turnEpochRef.current) setWorking(false);
            }
            return;
          }
          keepUnderNewWords();
          // Taken back for certain, the server would refuse that id for good.
          const certainRefusal = isCertainSendRefusal(response.status, body);
          if (certainRefusal) {
            noteCertainSendRefusal(clientId);
          } else if (!fixedClientId && !metadataClientId) {
            uncertainSendsRef.current.set(sessionId, { same: sameSend, clientId, at: Date.now(), known });
          }
          // The server committed this message but could not confirm its dispatch: it holds it, and
          // recovery delivers it. Not accepted for the composer (the error shows), but taken for a resend.
          if (body?.dispatch_error === 'dispatch_pending') onAccepted?.();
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
            } else if (body?.code === 'bot_unavailable') {
              setError(t('topics.partnerGoneUnsent'));
            } else {
              const parsed = body ? selectApiErrorFields(body, '') : null;
              const reason = parsed
                ? parsed.code ? t(`errors.${parsed.code}`, { defaultValue: parsed.fallback }) : parsed.fallback
                : typeof body?.detail === 'string' ? body.detail : '';
              setError(!reason || isBareCode(reason) ? unsent : reason);
            }
          }
          return kept ? 'kept' : false;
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
        // The instance holds this message now, whatever page the reader is on.
        onAccepted?.();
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
          // An undecided row now knows its place. A steer (P1, still being taken
          // into the Turn) stays in the transcript; only a genuinely queued or held
          // message goes to the strip. A message sent now is steering only when the
          // server admitted it as one, so its state decides, not this page's setting.
          answerPendingSend(
            clientId,
            STEERING_STATES.has(String(body.state ?? '')) || body.state === 'reserved' || body.next_turn === true ? 'transcript' : 'queue',
            body,
          );
          // Held until it can be handed over: nothing works on it yet, and its Turn says so when it starts.
          // A Turn that ran before it, or has started since, goes on.
          if (body.state === 'reserved' && body.dispatch_pending === true && !wasWorking
            && turnEpochAtSend === turnEpochRef.current) setWorking(false);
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
        if (isCompleteSentRow(body, text)) {
          await (latestWindow ?? (historicalWindowRef.current ? moveToLatest() : null));
          if (sessionId !== sessionIdRef.current) return;
          appendMessage(body);
          // Not drawn in the transcript (undecided, or a queue guess a turn ending
          // beat): it appears there in this render, and the transcript follows it.
          if (place !== 'transcript') setSentRowFollow((n) => n + 1);
        } else {
          // The server accepted the send without returning a full transcript row
          // (for example, a 202 delivery acknowledgement whose snapshot was already
          // cleared on acceptance). Keep the pending row in the transcript until
          // message.new or a post-send tail read delivers the durable row — never
          // replace the user's words with an empty placeholder.
          await (latestWindow ?? (historicalWindowRef.current ? moveToLatest() : null));
          if (sessionId !== sessionIdRef.current) return;
          settledLater = true;
          answerPendingSend(clientId, 'transcript', body);
          queuedSendsRef.current.set(clientId, {
            sessionId,
            deliveryId: String(body?.id ?? ''),
            afterQueueRead: queueReadGenerationRef.current,
            afterTranscriptRead: transcriptReadGenerationRef.current,
          });
          if (place !== 'transcript') setSentRowFollow((n) => n + 1);
          if (!historicalWindowRef.current) void reconcile({ force: true });
        }
      } catch {
        keepUnderNewWords();
        if (!fixedClientId && !metadataClientId) uncertainSendsRef.current.set(sessionId, { same: sameSend, clientId, at: Date.now(), known });
        if (!metadata?.quick_reply_for) {
          void api.recoverSessionDraftAfterRejectedSend(sessionId);
        }
        if (sessionId === sessionIdRef.current) {
          // The request may have raced a turn owned by another tab or source.
          // Reconcile rather than clearing that turn's Stop state optimistically.
          void syncTurnStateRef.current?.();
          setWorking(false);
          setError(unsent); // No answer: what is thrown is the browser's own word for it.
        }
        // Recovery belongs to the original session, while UI mutation is gated
        // above. Returning false also lets an unmounted old Composer persist its
        // submitted text after navigation.
        return kept ? 'kept' : false;
      } finally {
        // Every outcome ends the pending row, in the same render as the row that
        // replaces it (or the error and restored draft that withdraw it).
        if (!settledLater) settlePendingSend(clientId);
        // Answered either way: the instance holds it, or the composer gets it back.
        if (keepUntilAnswered && !kept) settleSend(sessionId, clientId);
      }
    },
    [
      sessionId,
      api,
      cancelPendingDraftSave,
      cancelPendingUnreadJump,
      appendMessage,
      addPendingSend,
      answerPendingSend,
      settlePendingSend,
      botConversation,
      steerSetting,
      readerPrincipal,
      refreshQueue,
      reconcile,
      markWorking,
      reloadLatestMessages,
      t,
      canSend,
      reviseLatestEnabled,
    ],
  );

  // @ mention source (docs/plans/bots.md D3): the Owner's Bots first, then
  // Contacts (partner chats only: Avibe friends, partners of his other Avibes,
  // and ordinary mail addresses), then every enabled Agent — all filtered
  // client-side from already-loaded state. An Agent that is a Bot appears once.
  const searchAgents = useCallback(
    async (query: string): Promise<MentionSearchResult[]> => {
      const q = query.trim().toLowerCase();
      // The live Bot list decides which Agents are Bots: this page's Agent rows are
      // a bootstrap snapshot, and a Bot removed since then is an Agent again.
      const botAgents = liveBotAgentNames({ bots, listed: botsListed, canManage: canManageBots });
      const botResults: MentionSearchResult[] = bots
        .filter((bot) => !q || botDisplayName(bot).toLowerCase().includes(q) || bot.handle.includes(q))
        .map((bot) => ({ kind: 'bot', handle: bot.handle, display_name: botDisplayName(bot), avatar: bot.avatar }));
      const matchingContacts = contactMentionEntries.filter(
        (entry) =>
          !q || entry.display_name.toLowerCase().includes(q) || entry.address.toLowerCase().includes(q),
      );
      // Keep Agents below reachable in the unfiltered `@` list even when Contacts is large;
      // typing any filter searches every Contact without capping.
      const shownContacts = q ? matchingContacts : matchingContacts.slice(0, 8);
      const contactResults: MentionSearchResult[] = shownContacts.map((entry) => ({
        kind: 'mail',
        address: entry.address,
        display_name: entry.display_name,
        has_name: entry.has_name,
      }));
      const agentResults: MentionSearchResult[] = agents
        .filter((a) => isSelectableAgent(a, botAgents))
        // Names with the marker terminator (`>`) or a newline can't round-trip
        // through @<agent:name>, so they aren't mentionable.
        .filter((a) => !/[>\n]/.test(a.name))
        .filter((a) => !q || a.name.toLowerCase().includes(q))
        .map((a) => ({ kind: 'agent', name: a.name, agent_id: a.id, backend: a.backend, description: a.description }));
      return [...botResults, ...contactResults, ...agentResults];
    },
    [agents, bots, botsListed, canManageBots, botDisplayName, contactMentionEntries],
  );

  // # reference source: search the reader's topic list (partner topics and
  // ordinary chats in list order, excluding the chat they are in).
  const searchSessions = useCallback(
    async (query: string) => {
      const q = query.trim();
      const rows = await searchTopicList({ q, limit: 12, exclude: sessionId });
      return rows.map((row) => ({
        session_id: row.id,
        title: row.title,
        partner: row.partner,
        agent_backend: row.agent_backend,
      }));
    },
    [searchTopicList, sessionId],
  );

  // One action path serves inline view changes and external launches. Every
  // target first ensures the page; an open he made himself also offers the
  // first-build sentence in the composer. Only the inline target changes this
  // chat's remembered surface.
  const performShowPageAction = useCallback(
    async (sid: string, target: 'inline' | 'prepare', fromUser: boolean): Promise<'opened' | 'staged' | 'failed'> => {
      if (!canOpenShowPage || showPageClosed) return 'failed';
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
        return 'opened';
      }
      const request = ++showPageRequestRef.current;
      setShowPageBusy(true);
      try {
        // The UI language picks the stock page a NEW page starts with.
        const res = await api.ensureShowPage(sid, i18n.language.toLowerCase().startsWith('zh') ? 'zh' : 'en');
        // Bail if the user switched chats or explicitly selected Chat while ensure
        // was in flight. The request id closes the same-session ?view=chat race.
        if (sessionIdRef.current !== sid || showPageRequestRef.current !== request) return 'failed';
        if (res?.ok) {
          // First open puts the build request into the composer, focused, and he
          // sends it himself: one tap sent it before, twice by mistake (2026-12).
          // Nothing is sent here. A staged inline open stays in Chat so the
          // sentence is in view (the composer is hidden under the page); when it
          // could not be staged, or the open was a passive restore of the
          // remembered view, the page opens as before and his next open offers
          // it. Never on a read-only (archived) session: the header withdraws
          // the toggle there, so this backstops a raced invocation.
          const offerPrompt = !closed && (res.existed === false || showPagePromptPendingRef.current.has(sid));
          const staged = offerPrompt && fromUser
            && (composerRef.current?.stageLine(t('chat.showPage.prompt')) ?? false);
          if (staged) showPagePromptPendingRef.current.delete(sid);
          else if (offerPrompt) showPagePromptPendingRef.current.add(sid);
          if (target === 'inline' && !staged) {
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
          return staged ? 'staged' : 'opened';
        }
        return 'failed';
      } catch {
        // apiFetch already surfaced a toast; stay in chat view.
        return 'failed';
      } finally {
        if (sessionIdRef.current === sid && showPageRequestRef.current === request) {
          setShowPageBusy(false);
        }
      }
    },
    [canCreateShowPage, canOpenShowPage, closed, showPageClosed, api, t, i18n],
  );

  const prepareShowPageLaunch = useCallback(
    async (sid: string) => (await performShowPageAction(sid, 'prepare', true)) !== 'failed',
    [performShowPageAction],
  );

  const toggleShowPage = useCallback(async () => {
    const sid = sessionId;
    if (!sid) return;
    if (showPageMode) {
      selectChatView(sid, true);
      return;
    }
    await performShowPageAction(sid, 'inline', true);
  }, [performShowPageAction, selectChatView, sessionId, showPageMode]);

  // Restore a session's last selected surface after its authoritative row loads.
  // Explicit chat/message deep links win, and archived sessions permanently fall
  // back to Chat because their Show Page is offline.
  useEffect(() => {
    const sid = sessionId;
    if (!sid || session?.id !== sid || showPageRestoreAttemptRef.current === sid) return;
    if (showPageClosed) {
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
    // A passive restore never stages the sentence: only his own open does.
    void performShowPageAction(sid, 'inline', false).finally(() => {
      if (sessionIdRef.current === sid && showPageRestoreAttemptRef.current === sid) {
        setShowPageViewResolved(true);
      }
    });
  }, [deepLinkMessageId, performShowPageAction, openedFromNotification, showPageClosed, session?.id, sessionId, showChatSignal, showPageRestoreAccess]);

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
    // it answers and the revision of that row as drawn. The backend records the
    // choice on THAT agent message (the message text is the label), so the lock
    // derives from one authoritative field. Returns sendMessage's result so the
    // group can unlock on a failed send.
    (messageId: string, choice: string, drawnRevision?: number | null) => {
      const held = !reviseLatestEnabled
        ? null
        : drawnRevision !== undefined
          ? (typeof drawnRevision === 'number' && Number.isSafeInteger(drawnRevision) && drawnRevision > 0
            ? { message_id: messageId, revision: drawnRevision }
            : null)
          : heldRevisionForMessage(
              messagesRef.current.find((row) => row.id === messageId),
              true,
            );
      return sendMessage(choice, undefined, {
        quick_reply_for: messageId,
        ...(held ? { held_revision: held } : {}),
      }).then((outcome) => outcome !== 'kept' && outcome); // Only a message typed in the box is ever `kept`.
    },
    [reviseLatestEnabled, sendMessage],
  );

  const handleFailureRetry = useCallback(async (messageId: string, options?: FailureRetryOptions): Promise<boolean> => {
    const sid = sessionId;
    if (!sid || !canSend) return false;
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
        setMessages((current) => applyMessageUpdateById(current, notice));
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
        else if (body.state === 'claimed') void reconcile({ force: true });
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
  }, [sessionId, canSend, api, appendMessage, reconcile, reloadLatestMessages, refreshQueue, refreshSessionRow, t]);

  // A canceled quota continuation: read its notice again through the window read, so the
  // row shows the server's restored notice even if that row's message.updated was missed.
  // Resolves once the row shows it (committed), so the notice can move focus to its Retry.
  const handleQuotaContinuationSettled = useCallback(async (messageId: string): Promise<void> => {
    const sid = sessionId;
    if (!sid) return;
    const res = await api.listSessionMessages(sid, { aroundId: messageId, limit: 1, cache: false });
    if (sid !== sessionIdRef.current) return;
    const fresh = res.messages.find((row) => row.id === messageId);
    if (!fresh) return;
    flushSync(() => setMessages((current) => applyMessageUpdateById(current, fresh)));
  }, [sessionId, api]);

  // 「急停」 ends the running Turn of whoever answers here, whatever room it works for.
  const stopMessage = useCallback(async () => {
    if (!sessionId) return;
    setError(null);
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
        } else if (res.code !== 'successor_running') {
          // (That code: the pressed Turn was over already, and the work after it is left alone.)
          // The stop didn't reach the backend (e.g. 503); the turn may still be
          // live, so keep Stop available + surface the failure.
          setError(res.detail ? String(res.detail) : t('chat.stopFailed'));
        }
      }
    } catch (err) {
      // The cancel request itself threw (network) — surface it; keep Stop.
      if (sessionId === sessionIdRef.current) setError(errorMessage(err) ?? String(err));
    }
  }, [api, sessionId, t, syncTurnState]);

  const removeQueued = useCallback(
    async (messageId: string) => {
      if (!sessionId) return;
      setQueue((prev) => prev.filter((m) => m.id !== messageId)); // optimistic
      try {
        const { removed } = await api.removeQueuedMessage(sessionId, messageId);
        if (!removed) void refreshQueue(); // no longer there to take back: show what the server holds
      } catch {
        void refreshQueue(); // restore on failure
      }
    },
    [api, sessionId, refreshQueue],
  );

  // Send again, on an unconfirmed typed message: its words and files go out as an ordinary new
  // message (queued or steered by the Session's usual rules), and only once the server has taken
  // that one does the old row go. Until then the row is hidden, not removed: any other outcome
  // (a refused or failed send, a failed read) shows it again, so the words are never in neither place.
  const setResending = useCallback((id: string, on: boolean) => {
    if (on) resendingRef.current.add(id);
    else resendingRef.current.delete(id);
    setResendingIds(new Set(resendingRef.current));
  }, []);
  const dismissSentAgain = useCallback(async (sid: string, id: string) => {
    for (let attempt = 0; attempt < 3; attempt += 1) {
      if (attempt) await new Promise((resolve) => setTimeout(resolve, 1000 * attempt));
      try {
        await api.removeQueuedMessage(sid, id, { quiet: true });
        return true;
      } catch {
        /* try again */
      }
    }
    return false;
  }, [api]);
  const sendUnconfirmedAgain = useCallback(
    async (item: WorkbenchMessage) => {
      const sid = sessionId;
      if (!sid || resendingRef.current.has(item.id)) return;
      const { text, attachments, references, quote, passages: inside } = resendParts(item);
      setResending(item.id, true);
      let accepted = false;
      try {
        await sendMessage(text, attachments, undefined, references, {
          keepDraft: true,
          quote,
          inside,
          clientId: RESEND_ID_PREFIX + item.id,
          onAccepted: () => { accepted = true; },
        });
        if (!accepted) return;
        // The new message is in. Dismiss the old row: if that fails the row stays hidden here (a reload
        // shows it again), never offered for a second send in this page.
        const dismissed = await dismissSentAgain(sid, item.id);
        if (dismissed) setQueue((prev) => prev.filter((m) => m.id !== item.id));
      } finally {
        // Dismissed: the id stays until a queue read no longer lists the row (see refreshQueue).
        if (!accepted) setResending(item.id, false);
      }
    },
    [dismissSentAgain, sessionId, sendMessage, setResending],
  );

  // Pull a queued message back into the composer (to edit / resend) and drop it
  // from the queue. Delete server-side FIRST and only append the text once the
  // row is actually gone — otherwise a failed delete would leave the message
  // both queued (still scheduled to send) and editable in the composer, i.e. a
  // duplicate turn. Append (not replace) so an existing draft isn't clobbered.
  const recallQueued = useCallback(
    async (item: WorkbenchMessage) => {
      const sid = sessionId;
      // An input that takes no words now (a voice take is being written into it) would lose them.
      if (!sid || (composerRef.current && !composerRef.current.canRestoreUnsent())) return;
      try {
        const { removed } = await api.removeQueuedMessage(sid, item.id, { recall: true });
        // The user left this chat during the request: the words wait in its draft, not in another chat's composer.
        if (sessionIdRef.current !== sid || !composerRef.current) {
          if (!removed || !item.text) return;
          const { text } = await api.getSessionDraft(sid);
          const draft = text.trim() ? `${text} ${item.text}` : item.text;
          if (item.quote?.state === 'ok' && !sessionDraftQuotes.get(sid)) sessionDraftQuotes.set(sid, item.quote);
          for (const passage of passagesOf(item)) passages.add(sid, passage);
          api.cacheSessionDraft(sid, draft);
          await api.setSessionDraft(sid, draft);
          return;
        }
        // ``removed: false`` means the row was already gone (double-click, or a
        // concurrent flush/other tab). Don't stage the text — that would requeue
        // a duplicate — just resync the queue.
        if (!removed) {
          void refreshQueue();
          return;
        }
        setQueue((prev) => prev.filter((m) => m.id !== item.id));
        if (item.quote?.state === 'ok' && !sessionDraftQuotes.get(sid)) setDraftQuote(item.quote);
        for (const passage of passagesOf(item)) passages.add(sid, passage);
        if (item.text) composerRef.current?.appendText(item.text);
      } catch {
        if (sessionIdRef.current === sid) void refreshQueue();
      }
    },
    [api, sessionId, refreshQueue, setDraftQuote],
  );

  const sendQueueNow = useCallback(async () => {
    // Promote the exact FIFO head: steer the current turn without interrupting
    // it, or start a new turn if idle. Only a compatible prefix may be claimed.
    const sid = sessionId;
    if (!sid || heldQueue.length === 0 || sendingQueueNow || isQueueDeliveryFenced(heldQueue[0])) return;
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
    const messageId = heldQueue[0].id;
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
  }, [api, sessionId, heldQueue, sendingQueueNow, t, refreshQueue, markWorking, botForSession, botDisplayName]);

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
    if (tappedRef.current?.id !== targetMsg) {
      tappedRef.current = { id: targetMsg, atEnd: session?.id !== sessionId || followingTailRef.current };
    }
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
    // Only this message: he may have tapped another one meanwhile.
    const clearParam = () => {
      const next = new URLSearchParams(window.location.search);
      if (next.get('msg') !== targetMsg) return;
      next.delete('msg');
      setSearchParams(next, { replace: true });
    };

    // Deep-link jump takes ownership of the transcript: retire any pending Find or unread navigation.
    cancelFindForSendRef.current?.();
    cancelPendingUnreadJump();

    // A notification tap (?from=notification) always lands on the latest
    // message and stays pinned to the tail, even when newer rows arrived after
    // the notified message. Centering on a specific message is reserved for
    // explicit message links (in-app Search, mentions, shared links). Whoever has
    // pulled up since the tap is reading already, and stays where they are.
    if (openedFromNotification) {
      if (tappedRef.current.atEnd && !followingTailRef.current) {
        clearParam();
        return;
      }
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
      linkWindowRef.current += 1;
      setMessages((prev) => fenceWindowAgainstHeld(prev, window));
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
        linkWindowRef.current += 1;
        setMessages((prev) => fenceWindowAgainstHeld(prev, window));
        noteServed(requestSessionId, res);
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
    if (!deepLinkMessageId) handledJumpRef.current = tappedRef.current = null;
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
  const currentSessionInboxUnread = sessionId ? inbox.unreadBySession[sessionId] ?? 0 : 0;
  const currentSessionMarkedUnread = Boolean(sessionId && inbox.markedUnread?.has(sessionId));
  const inboxUnreadLoaded = inbox.unreadLoaded ?? true;
  const seenRevisionsTimerRef = useRef<number | null>(null);
  const pendingSeenFlushRef = useRef<{
    sessionId: string;
    tracker: typeof visitRevisions;
    rows: readonly WorkbenchMessage[];
  } | null>(null);
  const cancelSeenRevisionsTimer = useCallback(() => {
    if (seenRevisionsTimerRef.current !== null) {
      window.clearTimeout(seenRevisionsTimerRef.current);
      seenRevisionsTimerRef.current = null;
    }
    pendingSeenFlushRef.current = null;
  }, []);
  const seenRevisionsContextRef = useLatestRef({
    sessionId,
    reviseLatestEnabled,
    canChat,
    visitRevisions,
  });
  const flushSeenRevisions = useCallback(
    (sid: string, tracker: VisitRevisionTracker, rows: readonly WorkbenchMessage[]) => {
      drainSeenRevisionsBatches(api, sid, tracker, rows, (targetSessionId) =>
        targetSessionId === sessionIdRef.current ? messagesRef.current : null,
      );
    },
    [api],
  );
  const scheduleSeenRevisionsFlush = useCallback(() => {
    const ctx = seenRevisionsContextRef.current;
    if (!ctx.reviseLatestEnabled || !ctx.canChat || !ctx.sessionId) return;
    const rows = messagesRef.current;
    if (!ctx.visitRevisions.hasUnsentSeenRevisions(rows)) return;
    pendingSeenFlushRef.current = {
      sessionId: ctx.sessionId,
      tracker: ctx.visitRevisions,
      rows,
    };
    if (seenRevisionsTimerRef.current !== null) return;
    seenRevisionsTimerRef.current = window.setTimeout(() => {
      seenRevisionsTimerRef.current = null;
      const pending = pendingSeenFlushRef.current;
      pendingSeenFlushRef.current = null;
      if (pending) {
        const currentRows =
          pending.sessionId === sessionIdRef.current ? messagesRef.current : pending.rows;
        flushSeenRevisions(pending.sessionId, pending.tracker, currentRows);
      }
    }, SEEN_REVISIONS_COALESCE_MS);
  }, [flushSeenRevisions, seenRevisionsContextRef]);
  useEffect(() => {
    scheduleSeenRevisionsFlushRef.current = scheduleSeenRevisionsFlush;
    return () => {
      const pending = pendingSeenFlushRef.current;
      cancelSeenRevisionsTimer();
      if (pending) {
        flushSeenRevisions(pending.sessionId, pending.tracker, pending.rows);
      }
    };
  }, [scheduleSeenRevisionsFlush, cancelSeenRevisionsTimer, flushSeenRevisions, sessionId, visitRevisions]);
  const conversationInFront = canMarkConversationRead({
    pageActive: pagePresented,
    routeSurfaceActive,
    sessionReady: !loading && session?.id === sessionId && hydratedTranscriptSessionId === sessionId,
    viewResolved: showPageViewResolved,
    historicalWindow,
    showPageActive,
    foregroundAppWindow: isDesktop && foregroundAppWindowId !== null,
  });
  // A message that comes while the window stands in front and nobody uses it: the server is told, so
  // that its push waits a little longer for a sign of life (30 s there) instead of being lost.
  useEffect(() => { if (sessionId) chatOpened(); }, [sessionId]);
  const arrivedRef = useRef<{ sessionId: string | undefined; shown: Map<string, number>; newest: string } | null>(null);
  useEffect(() => {
    const held = arrivedRef.current;
    if (!canChat || !sessionId || !conversationInFront || held?.sessionId !== sessionId) {
      arrivedRef.current = conversationInFront
        ? { sessionId, shown: new Map(messages.map((row) => [row.id, revisionOf(row) ?? 0])), newest: placeOf(messages.at(-1)) }
        : null;
      return;
    }
    // One that says something else now is as new: it may be unread again.
    const fresh = messages.filter((row) => {
      const had = held.shown.get(row.id);
      return had === undefined ? placeOf(row) > held.newest : (revisionOf(row) ?? 0) > had;
    });
    for (const row of messages) held.shown.set(row.id, revisionOf(row) ?? 0);
    // Only what has just come: not an older page, nor what a read fills in. Which of them would ring, the server knows.
    const unseen = fresh.filter((row) => row.author === 'agent' && !row.read_at);
    held.newest = placeOf(messages.at(-1)) || held.newest;
    if (unseen.length === 0 || isWindowInUse()) return;
    void api.markSessionRead(sessionId, undefined, {
      markRead: false, onScreen: unseen.slice(-20).map((row) => row.id), handleError: false,
    }).catch(() => undefined);
  }, [api, canChat, conversationInFront, messages, sessionId]);
  // Counts the signs of life that something unread was waiting for.
  const [signSeq, setSignSeq] = useState(0);
  const newestAgentMessageKey = useMemo(() => {
    for (let i = messages.length - 1; i >= 0; i -= 1) {
      const row = messages[i];
      if (row.author === 'agent') return `${row.id}:${revisionOf(row) ?? 0}`;
    }
    return '';
  }, [messages]);
  const wasInFrontForRef = useRef<string | null>(null);
  const prevMarkedForRef = useRef<{ sessionId: string; marked: boolean } | null>(null);
  const markHoldRef = useRef<{ sessionId: string; count: number; lastMessageKey: string } | null>(null);
  const prevMarkLocationKeyRef = useRef<string>(location.key);
  const readEpochRef = useRef(0);
  const inFlightReadRef = useRef<{
    sessionId: string;
    count: number;
    epoch: number;
    lastMessageKey: string;
    again: boolean;
  } | null>(null);
  // Clear manual-mark hold and refused-read memory when the reader actually leaves this chat
  // (different session, chat route no longer active) or explicitly reopens it via navigation
  // (location.key change), NOT on window blur, page hide, Show Page, or App window focus.
  useEffect(() => {
    const reopened = prevMarkLocationKeyRef.current !== location.key;
    prevMarkLocationKeyRef.current = location.key;
    if (!routeSurfaceActive || !sessionId || reopened) {
      wasInFrontForRef.current = null;
      prevMarkedForRef.current = null;
      markHoldRef.current = null;
      refusedReadRef.current = null;
      inFlightReadRef.current = null;
      readEpochRef.current += 1;
      return;
    }
    if (wasInFrontForRef.current && wasInFrontForRef.current !== sessionId) {
      wasInFrontForRef.current = null;
      refusedReadRef.current = null;
      inFlightReadRef.current = null;
      readEpochRef.current += 1;
    }
    if (prevMarkedForRef.current && prevMarkedForRef.current.sessionId !== sessionId) {
      prevMarkedForRef.current = null;
    }
    if (markHoldRef.current && markHoldRef.current.sessionId !== sessionId) {
      markHoldRef.current = null;
    }
  }, [location.key, routeSurfaceActive, sessionId]);
  useEffect(() => {
    // Org members without chat capability are viewers; viewing must not
    // consume the owner's unread state.
    if (!canChat) return;
    if (!conversationInFront) {
      refusedReadRef.current = null;
      inFlightReadRef.current = null;
      readEpochRef.current += 1;
      return;
    }
    const alreadyInFront = Boolean(sessionId && wasInFrontForRef.current === sessionId);
    const wasMarked = Boolean(
      sessionId &&
      prevMarkedForRef.current?.sessionId === sessionId &&
      prevMarkedForRef.current.marked,
    );
    if (inboxUnreadLoaded) {
      wasInFrontForRef.current = sessionId ?? null;
      prevMarkedForRef.current = sessionId ? { sessionId, marked: currentSessionMarkedUnread } : null;
    }
    if (!sessionId) {
      markHoldRef.current = null;
      refusedReadRef.current = null;
      inFlightReadRef.current = null;
      readEpochRef.current += 1;
      return;
    }
    // Trap 2: a chat already standing open in front (after initial unread hydration)
    // when marked unread stays marked until the reader leaves and returns, opens it anew,
    // or a new message arrives.
    if (currentSessionMarkedUnread) {
      const held = markHoldRef.current;
      if (held && held.sessionId === sessionId) {
        const newReplyArrived =
          currentSessionInboxUnread > held.count || newestAgentMessageKey !== held.lastMessageKey;
        if (!newReplyArrived) return;
        markHoldRef.current = null;
      } else if (inboxUnreadLoaded && alreadyInFront && !wasMarked) {
        markHoldRef.current = {
          sessionId,
          count: currentSessionInboxUnread,
          lastMessageKey: newestAgentMessageKey,
        };
        return;
      }
    } else if (markHoldRef.current?.sessionId === sessionId) {
      markHoldRef.current = null;
    }
    const count = Math.max(currentSessionInboxUnread, bootstrapUnreadPendingClear);
    if (count <= 0) {
      refusedReadRef.current = null;
      return;
    }
    const refused = refusedReadRef.current;
    if (refused?.sessionId === sessionId && refused.count === count) return;
    const inFlight = inFlightReadRef.current;
    if (inFlight?.sessionId === sessionId && inFlight.count === count && inFlight.epoch === readEpochRef.current) {
      if (newestAgentMessageKey !== inFlight.lastMessageKey) {
        inFlight.again = true;
      }
      return;
    }
    // Read by a sign of life, not by an open window (lib/signsOfLife).
    if (!isWindowInUse()) return onSignOfLife(() => setSignSeq((n) => n + 1));
    const readEpoch = readEpochRef.current;
    inFlightReadRef.current = {
      sessionId,
      count,
      epoch: readEpoch,
      lastMessageKey: newestAgentMessageKey,
      again: false,
    };
    const seenRows = messagesRef.current;
    const seenBatch = reviseLatestEnabled
      ? visitRevisions.takeUnsentSeenRevisions(seenRows)
      : null;
    if (seenBatch && seenBatch.entries.length > 0) {
      cancelSeenRevisionsTimer();
    }
    const markPromise =
      seenBatch && seenBatch.entries.length > 0
        ? markInboxRead(sessionId, undefined, seenBatch.entries)
        : markInboxRead(sessionId);
    void markPromise.then((applied) => {
      const sameEpoch = readEpochRef.current === readEpoch;
      const shouldRecheck = Boolean(
        inFlightReadRef.current?.epoch === readEpoch && inFlightReadRef.current.again,
      );
      if (inFlightReadRef.current?.epoch === readEpoch) {
        inFlightReadRef.current = null;
      }
      seenBatch?.finish(applied);
      if (applied && seenBatch && seenBatch.entries.length > 0) {
        const nextRows = sessionId === sessionIdRef.current ? messagesRef.current : seenRows;
        flushSeenRevisions(sessionId, visitRevisions, nextRows);
      }
      if (!applied) {
        if (sameEpoch) {
          refusedReadRef.current = { sessionId, count };
        }
      } else {
        if (refusedReadRef.current?.sessionId === sessionId) refusedReadRef.current = null;
        setBootstrapUnreadPendingClear(0);
        // Only rerun when a genuinely newer agent reply arrived while this read was in flight.
        if (sameEpoch && shouldRecheck) setSignSeq((n) => n + 1);
      }
    });
  }, [
    sessionId,
    location.key,
    currentSessionInboxUnread,
    currentSessionMarkedUnread,
    inboxUnreadLoaded,
    newestAgentMessageKey,
    bootstrapUnreadPendingClear,
    markInboxRead,
    conversationInFront,
    signSeq,
    canChat,
    reviseLatestEnabled,
    visitRevisions,
    cancelSeenRevisionsTimer,
    flushSeenRevisions,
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
          setMessages((prev) => fenceWindowAgainstHeld(prev, windowRows));
          noteServed(reqSessionId, res);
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
      if (isPendingTopicId(session.id)) {
        const roomMeta: { title?: string | null; pinned?: boolean } = {};
        if ('title' in changes) roomMeta.title = changes.title ?? null;
        if ('pinned' in changes && typeof changes.pinned === 'boolean') roomMeta.pinned = changes.pinned;
        if (Object.keys(roomMeta).length > 0) {
          updatePendingTopicMeta(session.id, roomMeta);
        }
        const routeChanges: Partial<WorkbenchSession> = {};
        for (const key of ['agent_id', 'agent_name', 'agent_backend', 'agent_variant', 'model', 'reasoning_effort', 'speed'] as const) {
          if (key in changes) {
            (routeChanges as Record<string, unknown>)[key] = changes[key];
          }
        }
        if (Object.keys(routeChanges).length > 0) {
          if (pendingTopic?.partner !== null && pendingPartner) {
            pendingPartnerRoute.change(routeChanges as Parameters<typeof pendingPartnerRoute.change>[0]);
          } else {
            // Pin the displayed Agent alongside a pending model/effort/speed pick so adoption never
            // applies a model chosen for one Agent onto a differently defaulted Project Agent.
            if (!('agent_name' in routeChanges) && !('agent_backend' in routeChanges) && session.agent_name) {
              routeChanges.agent_id = session.agent_id ?? null;
              routeChanges.agent_name = session.agent_name;
              routeChanges.agent_backend = session.agent_backend ?? undefined;
              routeChanges.agent_variant = session.agent_variant ?? undefined;
            }
            updatePendingTopicRoute(session.id, routeChanges);
          }
        }
        return;
      }
      const patchedId = session.id;
      editedSessionIdRef.current = patchedId;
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
  const navigateRef = useLatestRef(navigate);
  const refreshSessionRowRef = useLatestRef(refreshSessionRow);
  const handleSessionRenameStart = useCallback(() => {
    titleFieldRef.current?.startEditing();
  }, []);
  const handleSessionOpen = useCallback((id: string) => {
    navigateRef.current(`/chat/${encodeURIComponent(id)}`);
  }, [navigateRef]);
  const onScreenRef = useRef<string | undefined>(undefined);
  useEffect(() => {
    onScreenRef.current = sessionId;
    return () => { onScreenRef.current = undefined; };
  }, [sessionId]);
  const handleSessionArchived = useCallback((archivedId: string) => {
    if (onScreenRef.current !== archivedId) return; // He has gone on to another chat or page; he stays there.
    cancelPendingDraftSave(archivedId);
    if (partnerTopic) goBack(); // To the list it was opened from, where 撤销 brings it back.
    else navigateRef.current('/inbox');
  }, [cancelPendingDraftSave, goBack, navigateRef, partnerTopic]);
  const handleSessionPatched = useCallback((changes: Partial<WorkbenchSession>, patchedSessionId: string) => {
    if (patchedSessionId !== sessionIdRef.current) return;
    sessionRowRefreshGateRef.current.invalidate();
    installServerSession((prev) => (prev && prev.id === patchedSessionId ? { ...prev, ...changes } : prev));
    // Pin updates only carry the changed sidebar field. A successful PATCH can
    // race a turn-end row read, so re-read the complete durable projection to
    // keep any newly materialized route in the header.
    void refreshSessionRowRef.current();
  }, [installServerSession, refreshSessionRowRef]);
  const canMoveTopic = metadataWritable && isMovableTopicSession(session, mainChat);
  const handleSessionMoveStart = useCallback(() => {
    const id = sessionIdRef.current;
    if (id) setMoveDialogSessionId(id);
  }, []);
  const handleTopicMoved = useCallback(
    (movedSessionId: string, to: TopicPlace) => {
      handleSessionPatched({ project_id: to }, movedSessionId);
    },
    [handleSessionPatched],
  );
  const handleBecamePartner = useCallback(
    (bot: Bot) => {
      handleSessionPatched(
        {
          scope_id: null,
          project_id: null,
          visibility: 'foreground',
          title: bot.display_name || null,
          ...(bot.agent_name ? { agent_name: bot.agent_name } : {}),
        },
        bot.session_id,
      );
      sessionRowRefreshGateRef.current.invalidate();
      void workbenchEventsCallbacksRef.current.refreshSessionRow();
    },
    [handleSessionPatched],
  );
  const moveDialogOpen = canMoveTopic && session != null && moveDialogSessionId === session.id;
  const {
    actions: sessionActions,
    archiveDialog: sessionArchiveDialog,
    partnerDialog: sessionPartnerDialog,
    requestArchive,
    canArchive,
  } = useSessionActions({
    session,
    writable: metadataWritable,
    lifecycleWritable: writable,
    botSession: mainChat,
    // Rename focuses the header's existing click-to-edit title instead of adding
    // a second editor for the same field.
    onRenameStart: handleSessionRenameStart,
    onMoveStart: canMoveTopic ? handleSessionMoveStart : undefined,
    onOpenSession: handleSessionOpen,
    onArchived: handleSessionArchived,
    // The provider cache feeds the sidebar, not this page's own session copy. The
    // write resolves after an await, so only patch if we're still on that session.
    onSessionPatched: handleSessionPatched,
    onBecamePartner: handleBecamePartner,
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
  const viewState = isPendingCreate || adoptedOnRender !== null
    ? 'ready'
    : chatSessionViewState({
        routeSessionId: sessionId ?? '',
        loadedSessionId: session?.id ?? null,
        hydratedTranscriptSessionId,
        failedBootstrapSessionId,
        snapshotSessionId: chatSnapshotView?.sessionId ?? null,
      });
  const conversationBot = answers.bot;
  // A removed partner leaves its topics to read, under the handle it had.
  const topicPartnerName = topicPartner ? (conversationBot ? botDisplayName(conversationBot) : topicPartner) : null;
  const agentDisplayName = topicPartnerName
    ?? (session ? sessionAgentDisplayName(session, agents, t('common.removedAssistant')) : '');
  const isBotTarget = Boolean(
    conversationBot
    || (mainChat
      && !session?.project_id
      && (session?.metadata?.kind === 'bot' || session?.metadata?.kind === 'main')),
  );
  const details = botConversation
    ? conversationDetails(detailsHidden, showAgentActivity)
    : { executionProcess: showAgentActivity, harnessMessages: true, backgroundTasks: true };
  const shownWorking = working && !partnerTopic;
  const handleLoadFindAroundWindow = useCallback(
    (windowSlice: WindowSliceSnapshot) => {
      // Advance transcript snapshot ownership so any in-flight close-time reloadLatestMessages
      // cannot overwrite a newly loaded Find window if Find was reopened before it settled.
      if (sessionIdRef.current) {
        beginTranscriptSnapshotRead(sessionIdRef.current)();
        noteServed(sessionIdRef.current, windowSlice);
      }
      setMessages((prev) => fenceWindowAgainstHeld(prev, windowSlice.messages));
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
    : topicPartnerName ?? (mainChat ? session?.title?.trim() || t('bots.mainDefaultName') : null);
  const [resetDialogSessionId, setResetDialogSessionId] = useState<string | null>(null);
  const [resetBusy, setResetBusy] = useState(false);
  const [resetError, setResetError] = useState<{ sessionId: string; message: string } | null>(null);
  const [unsupportedResetSessionIds, setUnsupportedResetSessionIds] = useState<Set<string>>(() => new Set());
  const resetBusyRef = useRef(false);

  const canResetConversation = Boolean(
    session
    && conversationBot
    && canSend
    && isBotResetSupported(session, agents, unsupportedResetSessionIds),
  );
  const resetDialogOpen = Boolean(session && conversationBot && canSend && resetDialogSessionId === session.id);
  const activeResetError = resetError && session && resetError.sessionId === session.id ? resetError.message : null;

  const loadedSessionId = session?.id ?? null;
  const openResetDialog = useCallback(() => {
    if (!loadedSessionId) return;
    setResetError(null);
    setResetDialogSessionId(loadedSessionId);
  }, [loadedSessionId]);
  const openContextRewrite = useCallback(() => {
    if (!loadedSessionId) return;
    void navigateRef.current(`/settings/experimental/source-filter/context/${encodeURIComponent(loadedSessionId)}`);
  }, [loadedSessionId, navigateRef]);
  const openRestorePoints = useCallback(() => {
    setSearchParams((prev) => {
      const next = new URLSearchParams(prev);
      next.set('panel', 'restore-points');
      return next;
    });
  }, [setSearchParams]);
  // Harness input waiting for its Turn is hidden with the delivered Harness rows;
  // what the user sent, and anything else, stays in the strip. Only the rows drawn
  // change: Send now still acts on the real queue head, and a hidden row that is held
  // still makes the strip say why (QueueStrip).
  const shownQueueRows = useMemo(() => {
    if (stripRows.length === 0) return EMPTY_QUEUE_ROWS;
    // A Retry input stays out of the strip unless it is held, when it carries the hold's reason.
    const strip = stripRows.filter(
      (row) => !isSendingRow(row) && !(isUnshownInput(row) && row.requires_explicit_retry !== true),
    );
    const visible = details.harnessMessages
      ? strip
      : strip.filter((row) => chatRowKind(row).kind !== 'harness');
    return visible.length === 0 ? EMPTY_QUEUE_ROWS : visible;
  }, [stripRows, details.harnessMessages]);

  const handleJumpToLatest = useCallback(() => {
    chatFind.clearSavedReadingPosition();
    cancelPendingUnreadJump();
  }, [chatFind.clearSavedReadingPosition, cancelPendingUnreadJump]);
  const goToMessage = useCallback((messageId: string) => {
    const next = new URLSearchParams(window.location.search);
    next.set('msg', messageId);
    // He names a message now. The tap on a notification that opened this chat only ever leads to the latest one.
    next.delete('from');
    setSearchParams(next, { replace: true });
  }, [setSearchParams]);
  const handleJumpHandled = useCallback(() => setJumpTarget(null), []);
  const handleUnreadJumpHandled = useCallback(() => setUnreadJumpTarget(null), []);
  const handleToggleActivityCard = useCallback(() => setActivityCardExpanded((v) => !v), []);
  const handleEnableActivity = useCallback(() => setAgentActivityVisibility(true), [setAgentActivityVisibility]);
  const handleDisableActivity = useCallback(() => setAgentActivityVisibility(false), [setAgentActivityVisibility]);
  const reactToMessage = useCallback((message: WorkbenchMessage, emoji: string, words: Passage | null = null) => {
    if (!sessionId) return;
    const sid = sessionId;
    void nativeHapticImpact('light');
    const bubble = words && document.querySelector<HTMLElement>(`[data-message-id="${CSS.escape(message.id)}"] [data-message-bubble]`);
    reactionTapsRef.current.put(message, emoji, words, {
      gone: bubble ? givingWay(bubble, message.marks ?? [], words) : [],
      send: (mine) => api.reactToMessage(sid, message.id, mine, revisionOf(message), words),
      show: (tapped) => setTappedReactions((held) => {
        const next = new Map(held);
        if (tapped.length) next.set(message.id, tapped);
        else next.delete(message.id);
        return next;
      }),
      saved: (stands) => setMessages((rows) => rows.map((row) => (row.id === message.id ? withStanding(row, stands) : row))),
      failed: (error) => {
        if (sessionIdRef.current !== sid) return;
        if ((error as Error).message !== 'message_changed') showToast(t('chat.react.failed'), 'error');
        else showToast(t('chat.react.changed'));
      },
    });
  }, [api, sessionId, showToast, t]);
  const uploadStagedAttachments = useCallback(
    async (
      targetSessionId: string,
      attachments: Parameters<typeof sendMessage>[1],
      isStale?: () => boolean,
    ): Promise<ComposerAttachment[] | null> => {
      if (!attachments?.length) return [];
      const uploadedAttachments: ComposerAttachment[] = [];
      for (const item of attachments) {
        if (isStale?.()) return null;
        if (item.status === 'ready' && item.token) {
          uploadedAttachments.push(item);
        } else if (item.file) {
          try {
            const res = await uploadWorkbenchAttachment(targetSessionId, item.file, item.localId);
            if (isStale?.()) return null;
            uploadedAttachments.push({
              ...item,
              status: 'ready',
              token: res.token,
              url: res.url,
              kind: res.kind,
              mime: res.mime,
              size: res.size,
              width: res.width ?? undefined,
              height: res.height ?? undefined,
            });
          } catch {
            return null;
          }
        }
      }
      return uploadedAttachments;
    },
    [],
  );

  const persistDeferredDraft = useCallback(
    (
      targetId: string,
      bodyText: string,
      readyItems: ComposerAttachment[] | undefined,
      startReaderEpoch: number,
    ) => {
      if (pendingTopicReaderEpoch() !== startReaderEpoch) return;
      if (bodyText.trim().length > 0) {
        api.cacheSessionDraft(targetId, bodyText);
        void api.setSessionDraft(targetId, bodyText).catch(() => undefined);
      }
      const readyDrafts: SessionDraftAttachment[] = (readyItems ?? [])
        .filter((item) => item.token && item.url)
        .map((item) => ({
          token: item.token,
          name: item.name,
          mime: item.mime,
          size: item.size,
          kind: item.kind,
          url: item.url,
          ...(typeof item.width === 'number' ? { width: item.width } : {}),
          ...(typeof item.height === 'number' ? { height: item.height } : {}),
        }));
      if (readyDrafts.length > 0 && sessionDraftAttachmentsCache.read(targetId).length === 0) {
        sessionDraftAttachmentsCache.write(targetId, readyDrafts);
      }
    },
    [api],
  );

  const finishOffPageDeferredSend = useCallback(
    async ({
      sessionId: targetId,
      text,
      attachments: uploadedAttachments,
      references,
      metadata,
      startReaderEpoch,
    }: {
      sessionId: string;
      text: string;
      attachments: ComposerAttachment[];
      references?: MentionReference[];
      metadata?: Record<string, unknown>;
      startReaderEpoch: number;
    }): Promise<boolean> => {
      const sameReader = () => pendingTopicReaderEpoch() === startReaderEpoch;
      // Drop the adopted snapshot so reopening this chat later in the same document
      // fetches the live transcript (including this off-page send) instead of painting
      // an empty pre-send adopted row.
      clearAdoptedSession(targetId);
      if (!sameReader()) return false;
      // User already left for Inbox, another route, or another chat after pressing Send:
      // never pull them back; finish the begun submission with the standard client_message_id
      // + unacknowledged-send record (lib/unacknowledgedSends) so lost responses never duplicate.
      const ready = (uploadedAttachments ?? []).filter((a) => a.status === 'ready');
      const refs = references ?? [];
      const readyDrafts: SessionDraftAttachment[] = ready
        .filter((item) => item.token && item.url)
        .map((item) => ({
          token: item.token,
          name: item.name,
          mime: item.mime,
          size: item.size,
          kind: item.kind,
          url: item.url,
          ...(typeof item.width === 'number' ? { width: item.width } : {}),
          ...(typeof item.height === 'number' ? { height: item.height } : {}),
        }));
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
                      width: a.width,
                      height: a.height,
                    })),
                  }
                : {}),
              ...(refs.length > 0 ? { references: refs } : {}),
            }
          : undefined;
      const clientId = (typeof metadata?.client_message_id === 'string' && metadata.client_message_id)
        ? metadata.client_message_id
        : newClientMessageId();
      const sentMetadata = {
        ...(metadata ?? {}),
        ...clientMessageMetadata(clientId),
      };
      const keepUntilAnswered = metadata?.input !== 'voice';
      if (keepUntilAnswered) {
        rememberSend({
          sessionId: targetId,
          clientId,
          text,
          attachments: readyDrafts,
        });
      }
      try {
        const sendOpts = {
          capturedOrigin: pendingTopic?.origin
            ?? (readerHomeMark && readerPrincipal
              ? { homeMark: readerHomeMark, principal: readerPrincipal }
              : undefined),
          fallbackOwnerKey: readerPrincipal ?? getLocalSnapshotPrincipal(),
        };
        const send = needsHomeRevalidationWait()
          ? await prepareWorkSendOrigin(sendOpts)
          : resolveWorkSendOriginSync(sendOpts);
        if (send.allowed) {
          const response = await apiFetch(`/api/sessions/${encodeURIComponent(targetId)}/messages`, {
            method: 'POST',
            headers: {
              'Content-Type': 'application/json',
              ...send.headers,
            },
            body: JSON.stringify({
              text,
              ...(content ? { content } : {}),
              metadata: sentMetadata,
            }),
          });
          const body = await response.json().catch(() => null);
          if (!sameReader()) return false;
          if (response.ok) {
            if (keepUntilAnswered) settleSend(targetId, clientId);
            if (body?.draft_advanced === true && body?.draft && typeof body.draft === 'object') {
              void api.reconcileSessionDraftAfterSend(targetId, body.draft);
            }
            return true;
          }
          if (isRetiredDuplicateReplay(response.status, body)) {
            if (keepUntilAnswered) settleSend(targetId, clientId);
            return true;
          }
          if (isCertainSendRefusal(response.status, body)) {
            noteCertainSendRefusal(clientId);
          }
        }
      } catch {
        // Network/response error: settle the in-flight marker and persist submitted words
        // and uploaded files into the session draft, matching the ordinary chat page.
      }
      if (!sameReader()) return false;
      if (keepUntilAnswered) settleSend(targetId, clientId);
      const currentCached = (api.getCachedSessionDraft(targetId) ?? '').trim();
      const recovered = currentCached.length > 0
        ? (text.trim().length > 0 && currentCached !== text.trim() ? `${text}\n\n${currentCached}` : currentCached)
        : text;
      persistDeferredDraft(targetId, recovered, uploadedAttachments, startReaderEpoch);
      return false;
    },
    [api, persistDeferredDraft],
  );

  const handleComposerSend = useCallback(
    async (
      text: string,
      attachments: Parameters<typeof sendMessage>[1],
      references: Parameters<typeof sendMessage>[3],
      metadata: Parameters<typeof sendMessage>[2],
    ) => {
      if (isPendingTopicId(sessionId)) {
        const pendingId = sessionId;
        if (readPendingTopic(pendingId)?.legacyUncertain) {
          return false;
        }
        // Fence every await across creation, upload, route PATCH, background POST, and draft
        // recovery against sign-out or principal switch so another reader's credentials/storage
        // are never touched by a previous reader's deferred send.
        const startReaderEpoch = pendingTopicReaderEpoch();
        const sameReader = () => pendingTopicReaderEpoch() === startReaderEpoch;
        const stillHere = () => sameReader() && mountedRef.current && sessionIdRef.current === pendingId;
        setPendingTopicSending(pendingId, true, text);
        const created = await retryPendingTopicCreate(pendingId, api, t('newSession.createFailed'));
        if (!sameReader()) return false;
        if (!created) {
          setPendingTopicSending(pendingId, false);
          return false;
        }
        const uploadedAttachments = await uploadStagedAttachments(
          created.id,
          attachments,
          () => !sameReader(),
        );
        if (!sameReader()) return false;
        if (uploadedAttachments === null) {
          if (stillHere()) showToast(t('chat.compose.attachmentFailed'), 'error');
          // Persist submitted words under the real session before adoption so Composer's
          // restoration never writes back into the pending recovery slot.
          const liveOnFail =
            (stillHere() ? composerRef.current?.readText() : undefined)
            ?? readPendingTopic(pendingId)?.draftText
            ?? '';
          const recoveredOnFail = liveOnFail.trim().length > 0
            ? (text.trim().length > 0 && liveOnFail !== text ? `${text}\n\n${liveOnFail}` : liveOnFail)
            : text;
          persistDeferredDraft(created.id, recoveredOnFail, undefined, startReaderEpoch);
          editedSessionIdRef.current = created.id;
          markPendingTopicAdopted(pendingId, created);
          setPendingTopicSending(pendingId, false);
          if (stillHere()) {
            navigate(`/chat/${encodeURIComponent(created.id)}`, { replace: true, viewTransition: false });
          }
          return false;
        }
        const entry = readPendingTopic(pendingId);
        const pendingPatch = entry ? buildPendingUpdatePayload(entry) : {};
        let adoptedRow: WorkbenchSession = created;
        if (Object.keys(pendingPatch).length > 0) {
          try {
            const patched = await api.updateSession(created.id, pendingPatch);
            if (!sameReader()) return false;
            if (patched) adoptedRow = patched;
          } catch (err) {
            if (!sameReader()) return false;
            if (stillHere()) setError(errorMessage(err) ?? String(err));
            // Adopt the created session without re-queuing the rejected route PATCH so the
            // ordinary adoption effect never retries it, while keeping both the rejected
            // submission and any newer draft typed while waiting intact.
            const liveNextDraft =
              (stillHere() ? composerRef.current?.readText() : undefined)
              ?? readPendingTopic(pendingId)?.draftText
              ?? '';
            const recovered = liveNextDraft.trim().length > 0
              ? (text.trim().length > 0 && liveNextDraft !== text ? `${text}\n\n${liveNextDraft}` : liveNextDraft)
              : text;
            persistDeferredDraft(created.id, recovered, uploadedAttachments, startReaderEpoch);
            editedSessionIdRef.current = created.id;
            markPendingTopicAdopted(pendingId, created);
            setPendingTopicSending(pendingId, false);
            if (stillHere()) {
              navigate(`/chat/${encodeURIComponent(created.id)}`, { replace: true, viewTransition: false });
            }
            return false;
          }
        }
        if (!sameReader()) return false;
        const liveNextDraft =
          (stillHere() ? composerRef.current?.readText() : undefined)
          ?? readPendingTopic(pendingId)?.draftText
          ?? '';
        if (liveNextDraft.trim().length > 0 && liveNextDraft !== text) {
          api.cacheSessionDraft(created.id, liveNextDraft);
          void api.setSessionDraft(created.id, liveNextDraft).catch(() => undefined);
        }
        editedSessionIdRef.current = created.id;
        markPendingTopicAdopted(pendingId, adoptedRow);
        setPendingTopicSending(pendingId, false);
        if (!stillHere()) {
          return await finishOffPageDeferredSend({
            sessionId: created.id,
            text,
            attachments: uploadedAttachments,
            references,
            metadata,
            startReaderEpoch,
          });
        }
        const sendOutcome = new Promise<boolean | 'kept'>((resolve) => {
          pendingImmediateSendRef.current = {
            sessionId: created.id,
            text,
            attachments: uploadedAttachments,
            references,
            metadata,
            startReaderEpoch,
            resolve,
          };
        });
        navigate(`/chat/${encodeURIComponent(created.id)}`, { replace: true, viewTransition: false });
        return await sendOutcome;
      }
      const inFlightPatch = inFlightAdoptedPatchRef.current;
      if (inFlightPatch && inFlightPatch.sessionId === sessionId) {
        const patchOk = await inFlightPatch.promise;
        if (!patchOk) return false;
      }
      let sendAttachments = attachments;
      if (sessionId && attachments?.some((item) => item.status === 'staged' && item.file)) {
        const uploaded = await uploadStagedAttachments(sessionId, attachments);
        if (uploaded === null) {
          showToast(t('chat.compose.attachmentFailed'), 'error');
          return false;
        }
        sendAttachments = uploaded;
      }
      const reader = sessionDraftQuotes.reader();
      const quote = sessionId ? sessionDraftQuotes.get(sessionId) : null;
      const inside = sessionId ? passages.in(sessionId, text) : [];
      const known = sessionId ? passages.known(sessionId) : [];
      const sent = sendMessage(text, sendAttachments, metadata, references, { fromComposer: true, quote, inside }).then((outcome) => {
        if (sessionId && outcome !== false) passages.sent(sessionId, known);
        return outcome;
      });
      if (!quote || !sessionId) return sent;
      // It leaves with the message, and the draft has it no more.
      const keep = (next: MessageQuote | null) => {
        const typed = api.getCachedSessionDraft(sessionId) ?? '';
        sessionDraftQuotes.set(sessionId, next);
        api.cacheSessionDraft(sessionId, typed);
      };
      keep(null);
      // What did not leave comes back whole: the composer restores the words, and this the quote.
      const giveBack = () => {
        if (reader !== sessionDraftQuotes.reader() || sessionDraftQuotes.get(sessionId)) return;
        // Saved as when he chose it: a message of pictures alone has no words whose return would save it.
        if (sessionId === sessionIdRef.current) setDraftQuote(quote);
        else keep(quote);
      };
      return sent.then((outcome) => {
        if (outcome === false) giveBack();
        return outcome;
      }, (error) => {
        giveBack();
        throw error;
      });
    },
    [api, finishOffPageDeferredSend, navigate, persistDeferredDraft, sendMessage, sessionId, setDraftQuote, showToast, t, uploadStagedAttachments],
  );

  // Flush any title/pinned/route edits made while pending through the regular row-refresh-gated writer,
  // tracking the in-flight promise so a first Send immediately after adoption waits for route updates first.
  useEffect(() => {
    const pendingPatch = pendingAdoptedPatchRef.current;
    if (!pendingPatch || !session || session.id !== pendingPatch.sessionId) return;
    pendingAdoptedPatchRef.current = null;
    const patchedId = session.id;
    const gate = sessionRowRefreshGateRef.current;
    editedSessionIdRef.current = patchedId;
    gate.invalidate();
    applyLocalSession((prev) => (prev && prev.id === patchedId ? { ...prev, ...pendingPatch.changes } : prev));
    const writes: Array<Promise<boolean>> = [];
    for (const [group, groupChanges] of bySessionWriteGroup(pendingPatch.changes)) {
      recordSessionRowWrite(session, groupChanges, true, group);
      writes.push(
        sendSessionPatch({ changes: groupChanges, gate, group }, patchedId).then((ok) => {
          void settleSessionPatch(patchedId, ok, group);
          return ok;
        }),
      );
    }
    const promise = Promise.all(writes).then((results) => results.every(Boolean));
    const tracked = { sessionId: patchedId, promise };
    inFlightAdoptedPatchRef.current = tracked;
    void promise.finally(() => {
      if (inFlightAdoptedPatchRef.current === tracked) {
        inFlightAdoptedPatchRef.current = null;
      }
    });
  }, [applyLocalSession, sendSessionPatch, session, settleSessionPatch]);

  // Flush a message submitted while the new topic was still being created once its real route mounts,
  // resolving back to handleComposerSend so Composer restores text & attachments if the send fails.
  useEffect(() => {
    const queued = pendingImmediateSendRef.current;
    if (!queued || !sessionId || queued.sessionId !== sessionId || !canSend) return;
    pendingImmediateSendRef.current = null;
    const persistFailedDeferredSubmission = () => {
      if (queued.text.trim().length > 0) {
        const existing = (api.getCachedSessionDraft(queued.sessionId) ?? '').trim();
        const combined =
          existing && existing !== queued.text.trim()
            ? `${queued.text}\n\n${existing}`
            : queued.text;
        api.cacheSessionDraft(queued.sessionId, combined);
        void api.setSessionDraft(queued.sessionId, combined).catch(() => undefined);
      }
      const readyDrafts: SessionDraftAttachment[] = (queued.attachments ?? [])
        .filter((item) => item.token && item.url)
        .map((item) => ({
          token: item.token,
          name: item.name,
          mime: item.mime,
          size: item.size,
          kind: item.kind,
          url: item.url,
          ...(typeof item.width === 'number' ? { width: item.width } : {}),
          ...(typeof item.height === 'number' ? { height: item.height } : {}),
        }));
      if (readyDrafts.length > 0 && sessionDraftAttachmentsCache.read(queued.sessionId).length === 0) {
        sessionDraftAttachmentsCache.write(queued.sessionId, readyDrafts);
      }
    };
    void sendMessage(queued.text, queued.attachments, queued.metadata, queued.references, { fromComposer: true }).then(
      (outcome) => {
        const ok = outcome !== false;
        if (!ok) persistFailedDeferredSubmission();
        queued.resolve(outcome === 'kept' ? outcome : ok);
      },
      () => {
        persistFailedDeferredSubmission();
        queued.resolve(false);
      },
    );
  }, [api, sendMessage, sessionId, canSend]);

  const unsentComposerBySessionRef = useRef<Map<string, boolean>>(new Map());
  const handleComposerAttachmentsChange = useCallback(
    (items: ComposerAttachment[]) => {
      if (sessionId && isPendingTopicId(sessionId)) {
        const files = items
          .map((item) => item.file)
          .filter((file): file is File => Boolean(file));
        updatePendingTopicStagedFiles(sessionId, files);
      }
    },
    [sessionId],
  );
  const handleComposerUnsentChange = useCallback(
    (hasUnsent: boolean) => {
      if (!sessionId) return;
      unsentComposerBySessionRef.current.set(sessionId, hasUnsent);
    },
    [sessionId],
  );

  // Leaving an untouched empty topic silently deletes it on the server; unsent text, attachments,
  // voice capture, quotes, messages, or any edit keep it. Populated in a layout effect so a fast
  // Back tap between paint and passive effects still sees the departing session's metadata/token.
  const leaveSnapshotBySessionRef = useRef<Map<string, {
    openedEmpty: boolean;
    token?: string;
    messagesCount: number;
    working: boolean;
    pendingCount: number;
    hasDraftQuote: boolean;
  }>>(new Map());
  useLayoutEffect(() => {
    if (!sessionId) return;
    if (isPendingTopicId(sessionId)) {
      leaveSnapshotBySessionRef.current.set(sessionId, {
        openedEmpty: true,
        messagesCount: 0,
        working: false,
        pendingCount: 0,
        hasDraftQuote: Boolean(sessionDraftQuotes.get(sessionId)),
      });
      return;
    }
    const row = session?.id === sessionId
      ? session
      : (adoptedOnRender?.id === sessionId ? adoptedOnRender : null);
    if (!row) return;
    const meta = row.metadata as Record<string, unknown> | undefined;
    leaveSnapshotBySessionRef.current.set(sessionId, {
      openedEmpty: typeof meta?.opened_empty_by === 'string' && meta.opened_empty_by.length > 0,
      token: openedEmptyTokenOf(row),
      messagesCount: messages.length,
      working,
      pendingCount: queueRows.length + undecidedSendRows.length + steerRows.length,
      hasDraftQuote: Boolean(sessionDraftQuotes.get(sessionId)),
    });
  }, [adoptedOnRender, messages.length, queueRows.length, session, sessionId, steerRows.length, undecidedSendRows.length, working]);

  useEffect(() => {
    const leavingId = sessionId;
    if (leavingId) {
      emptyTopicDiscardGeneration.set(leavingId, (emptyTopicDiscardGeneration.get(leavingId) ?? 0) + 1);
      const scheduled = scheduledEmptyTopicDiscards.get(leavingId);
      if (scheduled !== undefined) {
        window.clearTimeout(scheduled);
        scheduledEmptyTopicDiscards.delete(leavingId);
      }
    }
    return () => {
      if (!leavingId) return;
      const snapshot = leaveSnapshotBySessionRef.current.get(leavingId);
      const hasUnsentComposer = unsentComposerBySessionRef.current.get(leavingId) === true;
      const editedHere = editedSessionIdRef.current === leavingId;
      const leavingPendingEntry = isPendingTopicId(leavingId) ? readPendingTopic(leavingId) : null;
      const discardRealIfNoVoice = (targetId: string, token: string | undefined) => {
        const leavingEpoch = pendingTopicReaderEpoch();
        const discardGen = (emptyTopicDiscardGeneration.get(targetId) ?? 0) + 1;
        emptyTopicDiscardGeneration.set(targetId, discardGen);
        const stillCanceled = () => (
          pendingTopicReaderEpoch() !== leavingEpoch
          || emptyTopicDiscardGeneration.get(targetId) !== discardGen
        );
        void readVoiceTakesOrNull(targetId)
          .then((keptTakes) => {
            if (keptTakes === null || keptTakes.length > 0 || stillCanceled()) {
              if (!stillCanceled()) emptyTopicDiscardGeneration.delete(targetId);
              return;
            }
            emptyTopicDiscardGeneration.delete(targetId);
            void api.discardEmptySession(targetId, { keepalive: true, token }).then(({ deleted }) => {
              if (deleted) discardedEmptyTopics.add(targetId);
            });
          })
          .catch(() => {
            // Fail safe: if kept voice takes cannot be read, leave the empty chat intact
            // rather than risking discarding a session that still holds a recording.
            if (!stillCanceled()) emptyTopicDiscardGeneration.delete(targetId);
          });
      };
      const timer = window.setTimeout(() => {
        scheduledEmptyTopicDiscards.delete(leavingId);
        if (isPendingTopicId(leavingId)) {
          const current = readPendingTopic(leavingId);
          if (current && current === leavingPendingEntry && !current.sending) {
            if (!current.adopted) {
              discardPendingTopic(leavingId, api, leavingPendingEntry, {
                preserve: Boolean(
                  snapshot?.hasDraftQuote || hasUnsentComposer || hasPendingVoiceForSession(leavingId),
                ),
              });
            } else if (current.session && peekAdoptedSession(current.session.id) !== null) {
              // Fast Back / interrupted navigation unmounted ChatPage after markPendingTopicAdopted
              // before the adopted route committed its own passive mount effect: finish any queued
              // immediate send first, or discard if genuinely untouched so nothing is lost or stranded.
              const adoptedId = current.session.id;
              const queuedSend = pendingImmediateSendRef.current;
              if (queuedSend && queuedSend.sessionId === adoptedId) {
                pendingImmediateSendRef.current = null;
                void finishOffPageDeferredSend(queuedSend).then(
                  queuedSend.resolve,
                  () => queuedSend.resolve(false),
                );
                return;
              }
              const adoptedMeta = current.session.metadata as Record<string, unknown> | undefined;
              const adoptedOpenedEmpty =
                typeof adoptedMeta?.opened_empty_by === 'string' && adoptedMeta.opened_empty_by.length > 0;
              const adoptedTouched = Boolean(
                current.preserve
                || current.draftText.trim().length > 0
                || current.hasStagedFiles
                || current.pendingMeta
                || current.pendingRoute
                || snapshot?.hasDraftQuote
                || hasUnsentComposer
                || editedHere
                || editedSessionIdRef.current === adoptedId
                || hasPendingVoiceForSession(leavingId)
                || hasPendingVoiceForSession(adoptedId)
                || (api.getCachedSessionDraft(adoptedId) ?? '').trim().length > 0,
              );
              clearAdoptedSession(adoptedId);
              if (adoptedOpenedEmpty && !adoptedTouched) {
                discardRealIfNoVoice(adoptedId, openedEmptyTokenOf(current.session));
              }
            }
          }
          return;
        }
        if (
          snapshot?.openedEmpty
          && snapshot.messagesCount === 0
          && !snapshot.working
          && snapshot.pendingCount === 0
          && !snapshot.hasDraftQuote
          && !editedHere
          && !hasUnsentComposer
          && !hasPendingVoiceForSession(leavingId)
          && !(api.getCachedSessionDraft(leavingId) ?? '').trim()
        ) {
          discardRealIfNoVoice(leavingId, snapshot.token);
        }
      }, 0);
      scheduledEmptyTopicDiscards.set(leavingId, timer);
    };
  }, [api, finishOffPageDeferredSend, sessionId]);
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
            searchError={chatFind.searchError}
            onRetry={chatFind.retryFind}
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
      chatFind.searchError,
      chatFind.retryFind,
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
  const canShowTranscriptFooter = Boolean(sessionId && !closed && capabilities.can_use_vault_secrets);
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
  // Who hears what is written or said here, by name: a Bot's main chat, or a topic with it.
  const heardByName = conversationBotName;
  const heardByAvatar = conversationBot?.avatar ?? null;
  const sessionTitle = session?.title ?? null;
  const composeVoiceTarget = useMemo<VoiceTarget>(
    () =>
      heardByName
        ? { name: heardByName, avatar: heardByAvatar }
        : {
            name: sessionTitle || t('chat.untitled'),
            title: t('voice.composer.toSession', { title: sessionTitle || t('chat.untitled') }),
          },
    [heardByName, heardByAvatar, sessionTitle, t],
  );
  // Not known yet: which Agent the chat runs on, or the partner of a topic.
  const partnerUnread = partnerTopic && !partnerGone && !conversationBot && !botsListed;
  const showRoutePickerSkeleton = partnerUnread || Boolean(chatSnapshotView && !session?.agent_name);
  const canStop = canSend && offlineSessionId !== sessionId && working;
  // A topic is known as one before the list of partners is.
  const canShowRoutePicker = Boolean(canSend && !(partnerTopic && !conversationBot && !partnerUnread));
  const composeActions = useMemo(
    () =>
      !canShowRoutePicker || !session ? null : showRoutePickerSkeleton ? (
        // The picker's place holds a block until its route is known.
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
  const partnerCardSupported = hasNativeCapability('lockScreenProgress', 2);
  const observePartnerTopic = !partnerTopic || partnerCardSupported;
  useLiveActivityObservation(
    routeSurfaceActive
      && observePartnerTopic
      && observationAgentName
      && session
      && session.id === sessionId
      && viewState !== 'loading'
      && viewState !== 'failed'
      ? {
        sessionId: session.id,
        agentName: observationAgentName,
        sessionTitle: botConversation ? null : session.title || t('chat.untitled'),
        running: runtimeState.foreground === 'running',
        partner: botConversation,
        avatar: botConversation ? (conversationBot?.avatar ?? null) : null,
      }
      : { sessionId: null },
  );
  if (!sessionId) return <ChatMissing onBack={goBack} />;
  if (isPendingCreate && !pendingTopic) return <Navigate to="/" replace />;
  // Nothing is known of this chat yet, not even its row (opened by a link, or
  // before any list has it): a skeleton of the whole chat, never a spinner.
  if (viewState === 'loading') return <ChatPageSkeleton onBack={goBack} />;

  if (viewState === 'failed' || !session) {
    // A notification can outlive its chat. Its tap lands in the Inbox, not on an error.
    if (viewState === 'failed' && openedFromNotification && unavailableSessionId === sessionId) {
      return <Navigate to="/inbox" replace />;
    }
    const failed = (
      <div className="mx-auto flex w-full max-w-3xl flex-col gap-4 py-8">
        <button
          type="button"
          onClick={goBack}
          className="inline-flex items-center gap-1.5 text-[12px] text-cyan-ink hover:underline"
        >
          <ArrowLeft className="size-3.5" />
          {t('chat.back')}
        </button>
        {serviceMigrating ? (
          <ChatOfflineNotice migrating />
        ) : (
          <div className="rounded-md border border-destructive/40 bg-destructive/[0.06] px-3 py-2 text-[12px] text-destructive-ink">
            {error ?? t('chat.notFound')}
          </div>
        )}
      </div>
    );
    return unavailableSessionId === sessionId && discardedEmptyTopics.has(sessionId)
      ? <PassOverDiscardedTopic key={location.key} entry={location.key}>{failed}</PassOverDiscardedTopic>
      : failed;
  }

  // Loaded, and a later read answered that it is gone.
  const goneWhileOpen = failedBootstrapSessionId === sessionId && unavailableSessionId === sessionId;
  // A runtime-owned row never inherits the default Agent, so it borrows no avatar from it.
  const agentBackend = sessionAgentBackend(session, agents, readOnlyReason === 'system' ? null : defaultAgentName);
  const canUseRestorePoints = Boolean(
    capabilities.can_manage_instance
    && !readerProvisional
    && restorePointsStatus.enabled
    && agentBackend === 'vibey'
    && canSend
    && session,
  );
  const canUseContextRewrite = Boolean(
    capabilities.can_manage_instance
    && !readerProvisional
    && contextRewriteEnabled
    && agentBackend === 'vibey'
    && canSend
    && session,
  );
  const restorePointsOpen = canUseRestorePoints && searchParams.get('panel') === 'restore-points';
  const closeRestorePoints = () => {
    setSearchParams((prev) => {
      if (prev.get('panel') !== 'restore-points') return prev;
      const next = new URLSearchParams(prev);
      next.delete('panel');
      return next;
    }, { replace: true });
  };
  const handleRestorePointReturned = (
    result: RestorePointReturnResult,
    targetLabel: string,
    savedLabel: string | null,
  ) => {
    if (!session) return;
    const message = (result.saved_point_id || savedLabel)
      ? t('chat.restorePoints.returnToastWithBackup', { target: targetLabel })
      : t('chat.restorePoints.returnToast', { target: targetLabel });
    setRestoreReturnToast({ sessionId: session.id, message });
    void reloadLatestMessages();
    if (!isDesktop) closeRestorePoints();
  };
  const activeRestoreReturnToast =
    restoreReturnToast && restoreReturnToast.sessionId === session.id ? restoreReturnToast.message : null;
  // The points are the partner's, also seen from a topic.
  const restorePointsTitle = conversationBotName || session.title?.trim() || t('chat.untitled');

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
        key={composerKeyForSession(sessionId) ?? 'no-session'}
        requests={vaultRequests}
        onResolved={refreshVaultRequests}
        onProvisionRequestHidden={markVaultRequestHidden}
        onProvisionRequestDenied={denyVaultProvisionRequest}
        disabled={!canSend}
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
        // Below a notice the page begins under the toolbar already.
        style={windowChrome ? { paddingTop: 'max(0px, calc(var(--desktop-chat-toolbar-h) - var(--macos-stale-login-session-notice-h, 0px)))' } : undefined}
        className="fixed inset-x-0 bottom-0 top-[var(--macos-stale-login-session-notice-h,0px)] z-40 flex flex-col bg-background md:relative md:inset-auto md:z-auto md:-mx-10 md:-my-8 md:h-[calc(var(--app-vvh)-var(--macos-stale-login-session-notice-h,0px))] md:flex-row md:bg-transparent"
        onKeyDown={annotation.handleShortcutKeyDown}
        onPointerDownCapture={focusCanvas}
        {...fileDropHandlers}
      >
        <div className="relative flex min-h-0 min-w-0 flex-1 flex-col">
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
          topicPartner={topicPartnerName ? { name: topicPartnerName, avatar: conversationBot?.avatar ?? null } : null}
          partnerGone={partnerGone}
          canManageShowPage={canManageShowPage}
          canReadShowPageDetail={canReadShowPageDetail}
          canAnnotateShowPage={canSend}
          canManageInstance={capabilities.can_manage_instance}
          canPinToDock={capabilities.can_chat}
          sessionActions={sessionActions}
          onOpenFind={chatFind.openFind}
          onOpenRestorePoints={canUseRestorePoints ? openRestorePoints : undefined}
          onOpenContextRewrite={canUseContextRewrite ? openContextRewrite : undefined}
          onStop={canStop ? stopMessage : undefined}
          onResetConversation={canResetConversation ? openResetDialog : undefined}
          onRestoreTopic={endedTopic && archivedRestore.canRestore ? () => void archivedRestore.restore() : undefined}
          restoringTopic={archivedRestore.restoring}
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
            searchError={chatFind.searchError}
            onRetry={chatFind.retryFind}
            focusNonce={chatFind.focusNonce}
            onStep={chatFind.step}
            onClose={chatFind.closeFind}
          />
        )}
        {isPendingCreate && pendingTopic?.partner === null && agents.length === 0 && pendingAgentsError && !serviceMigrating && (
          <div role="alert" className="motion-appear mx-auto mt-3 flex w-full max-w-[1080px] items-center justify-between gap-2 rounded-md border border-destructive/40 bg-destructive/[0.06] px-3 py-2 text-[12px] text-destructive-ink">
            <span>{t('waits.loadErrorInitial')}</span>
            <button
              type="button"
              disabled={pendingAgentsLoading}
              onClick={() => {
                setPendingAgentsLoading(true);
                setPendingAgentsRetryTick((n) => n + 1);
              }}
              className="shrink-0 rounded border border-border bg-background px-2 py-0.5 text-[11px] font-medium text-foreground transition hover:bg-surface disabled:opacity-50"
            >
              {t('common.retry')}
            </button>
          </div>
        )}
        {(error || pendingTopic?.error || goneWhileOpen) && !serviceMigrating && (
          <div role="alert" className="motion-appear mx-auto mt-3 flex w-full max-w-[1080px] items-start gap-2 break-words rounded-md border border-destructive/40 bg-destructive/[0.06] px-3 py-2 text-[12px] text-destructive-ink">
            <div className="min-w-0 flex-1">
              {error ?? pendingTopic?.error ?? t('chat.notFound')}
              {!error && pendingTopic?.legacyUncertain ? (
                <Link
                  className="ml-2 underline underline-offset-2"
                  to={`/chat/${encodeURIComponent(pendingTopic.legacyUncertain.sessionId)}`}
                >
                  {t('newSession.inspectSession')}
                </Link>
              ) : null}
            </div>
            {!error && pendingTopic?.legacyUncertain && sessionId ? (
              <button
                type="button"
                data-dismiss-uncertain=""
                onClick={() => void dismissPendingTopicUncertain(sessionId, api, t('newSession.createFailed'))}
                aria-label={t('common.close')}
                title={t('common.close')}
                className="-mr-1 -mt-0.5 shrink-0 rounded p-1 text-destructive-ink/70 transition hover:bg-destructive/10 hover:text-destructive-ink focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
              >
                <X className="size-3.5" aria-hidden="true" />
              </button>
            ) : null}
          </div>
        )}
        {serviceMigrating || (offlineSessionId === sessionId && !offlineUnanswered) ? (
          <div className="shrink-0 px-3 pt-3 pb-2 md:px-8">
            <ChatOfflineNotice migrating={serviceMigrating} />
          </div>
        ) : <ChatAwayNotice connected={eventStreamConnected} />}
        <ChatMailFriendsContext.Provider value={mailFriendsEnabled ? mailFriends : null}>
          <ToolRewriteProvider
            bootstrapConfig={cachedBootstrapConfig}
            isOwner={Boolean(capabilities.can_manage_instance && !readerProvisional)}
            sessionId={sessionId ?? null}
          >
            <Transcript
            externalScrollRef={transcriptScrollRef}
          find={transcriptFind}
          findOverlay={transcriptFindOverlay}
          messages={shownRows}
          isLiveMessage={isLiveMessage}
          onGoToMessage={goToMessage}
          isLiveRevision={isLiveRevision}
          getPendingLiveRevisions={getPendingLiveRevisions}
          skeleton={Boolean(chatSnapshotView?.partial)}
          // A link still to be answered brings its own window, and a painted one is about to be replaced.
          fillHeld={Boolean(deepLinkMessageId) || Boolean(chatSnapshotView && offlineSessionId !== sessionId)}
          lastDetailAt={lastDetailAt}
          pendingIds={pendingRowIds}
          sendingIds={sendingRowIds}
          seenLater={seenInStrip}
          sentRowFollow={sentRowFollow}
          session={session}
          agentDisplayName={agentDisplayName}
          agentBackend={agentBackend}
          agents={agents}
          working={shownWorking}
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
          onQuotaContinuationSettled={handleQuotaContinuationSettled}
          onResetConversation={canResetConversation ? openResetDialog : undefined}
          provisionRequestsByMessage={provisionPlacement.byMessageId}
          onVaultRequestResolved={refreshVaultRequests}
          onRefreshMessages={refresh}
          onQuoteSelection={quoteSelectionToComposer}
          onQuoteMessage={quoteMessage}
          onReact={reactToMessage}
          onAskInNewSession={botConversation && !askedPartner ? undefined : askInNewSession}
          readOnly={!canSend}
          followingTailRef={followingTailRef}
          readerRestRef={readerRestRef}
          showHarnessMessages={details.harnessMessages}
            activity={transcriptActivity}
            footer={transcriptFooter}
            visitRevisions={visitRevisions}
            onRevisionShown={handleRevisionShown}
            surfaceVisible={!reviseLatestEnabled || chatSurfaceVisible}
          />
          </ToolRewriteProvider>
        </ChatMailFriendsContext.Provider>
        <ActivityStrip
          state={runtimeState}
          sessionId={sessionId ?? ''}
          enabled={bannerEnabled === true && details.backgroundTasks && !partnerTopic}
          inBotConversation={botConversation}
        />
        {canSend && <BrowserHandovers key={sessionId} sessionId={sessionId} active={pageActive && routeSurfaceActive} />}
        {canSend && <KeptVoiceTakeReconciler target={voiceTakeTarget} messages={messages} queue={queue} />}
        {/* Archive reclaims all unsent input (queued rows, pending rows, draft),
            so an archived chat loads with an empty queue. A stale tab can still be
            holding pre-archive rows, and every button here writes: Send now POSTs
            the flush, Recall appends into the disabled composer. */}
        {canSend && <PendingSendLine rows={undecidedSendRows} />}
        {canSend && <UnconfirmedRows rows={steerRows} onSendAgain={sendUnconfirmedAgain} onRemove={removeQueued} />}
        {canSend && (
          <QueueStrip
            queue={queueRows}
            rows={shownQueueRows}
            pendingIds={pendingRowIds}
            sendingIds={sendingRowIds}
            onRemove={removeQueued}
            onRecall={recallQueued}
            onSendNow={sendQueueNow}
            sendingNow={sendingQueueNow}
            botName={conversationBotName}
            leftoverSince={runtimeState.leftover_since}
            hasWaitingUser={userWaitingInTranscript}
          />
        )}
        {sessionId && !closed && capabilities.can_use_vault_secrets && pendingApprovals.length > 0 ? (
          <VaultApprovalFloat offscreen={offscreenApprovals} pending={pendingApprovals} onResolved={refreshVaultRequests} />
        ) : null}
        {/* key by session so the composer remounts per session — its draft-seeding
            + local value reset, instead of carrying across sessions (Codex P2).
            One mount per session: a chat painted from its snapshot keeps the same
            composer when the bootstrap lands, and the bootstrap's draft reaches it
            only while the reader has not touched it (see Composer ``initialDraft``). */}
        <AttachmentDownloadAnchor>
        {partnerGone ? (
          // The input would only invite words that cannot be sent: one line stands in its place,
          // whether the topic is still active or already ended.
          <ArchivedChatBar label={t('topics.partnerGone')} canRestore={false} onRestore={() => undefined} />
        ) : readOnlyReason === 'archived' && !endedTopic ? (
          <ArchivedChatBar
            topic={partnerTopic}
            canRestore={archivedRestore.canRestore}
            restoring={archivedRestore.restoring}
            archiveUnfinished={archivedRestore.archiveUnfinished}
            projectArchived={archivedRestore.projectArchived}
            projectName={archivedRestore.projectName}
            refused={archivedRestore.refused}
            notFound={archivedRestore.notFound}
            error={archivedRestore.error}
            onRestore={() => void archivedRestore.restore()}
          />
        ) : (writable || (closed && readOnlyReason !== null)) && <Compose
          key={composerKey}
          composerRef={composerRef}
          onInputReady={claimCarriedKeyboard}
          readVoiceContext={readVoiceContext}
          readHeldRevisions={readHeldRevisions}
          onSend={handleComposerSend}
          drawsSent={sendingSpoken}
          busy={shownWorking}
          sessionId={isPendingCreate ? undefined : (sessionId ?? undefined)}
          stageMedia={isPendingCreate}
          onAttachmentsChange={handleComposerAttachmentsChange}
          onUnsentContentChange={handleComposerUnsentChange}
          initialDraft={initialDraft}
          onDraftChange={onDraftChange}
          onSearchAgents={searchAgents}
          onSearchSessions={searchSessions}
          readOnlyReason={endedTopic ? null : readOnlyReason}
          ended={endedTopic}
          botName={heardByName}
          sendsNow={steerSetting}
          voiceTarget={composeVoiceTarget}
          above={aboveComposer}
          // Hidden with the rest of the chat surface in Show Page mode, which is
          // also where the header used to withdraw the picker. A Bot's route is
          // owner-only (PATCH /api/sessions/<bot_id> returns 403 otherwise).
          actions={composeActions}
        />}
        </AttachmentDownloadAnchor>
      </div>
      {activeRestoreReturnToast && (
        <RestorePointReturnToast
          message={activeRestoreReturnToast}
          placement={isDesktop ? 'desktop' : 'phone'}
          onDismiss={() => setRestoreReturnToast(null)}
        />
      )}
      </div>
      {restorePointsOpen && (
        <LazyDialog onFailed={closeRestorePoints}>
          <LazyRestorePointsPanel
            variant={isDesktop ? 'desktop' : 'phone'}
            sessionId={session.id}
            sessionTitle={restorePointsTitle}
            isBot={isBotTarget}
            running={working}
            returnAvailable={restorePointsStatus.return_available}
            onClose={closeRestorePoints}
            onReturned={handleRestorePointReturned}
          />
        </LazyDialog>
      )}
      {/* Archive confirm — mounted at the chat surface (not inside the header's
          popover) so the ⌘⇧D chord can open it in Show Page mode too. */}
      {sessionArchiveDialog}
      {sessionPartnerDialog}
      {moveDialogOpen && session && (
        <ChatTopicMoveHost
          session={session}
          onClose={() => setMoveDialogSessionId(null)}
          onMoved={handleTopicMoved}
        />
      )}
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

export { QueueRow, QueueStrip };
export { ChatHeaderBar };
export { Transcript };
export { ThinkingBubble, MessageRow, type MessageRowProps };
