// The conversation a chat paints before its bootstrap answers, read from the
// local message store (docs/plans/local-sync-store.md section 4.3). Every page,
// streamed row, and bootstrap the client receives is written to that store at
// the API layer, under its reader fence and wipe rules, so this module only
// reads: synchronously from the store's hot set when this document holds the
// conversation, otherwise from IndexedDB.
//
// A conversation paints once a bootstrap of it was stored (that is what gives
// the Agents, the default Agent, ``can_chat``, and the message font size), and
// only its newest rows with no gap among them, at most as many as a bootstrap
// returns.

import type { VibeAgentBrief, WorkbenchMessage, WorkbenchSession, WorkbenchSessionBootstrap } from '../context/ApiContext';
import { pruneLocalSnapshots, subscribeLocalSnapshotPrincipal, getLocalSnapshotPrincipal } from './localSnapshots';
import {
  knownLocalStoreChat,
  readLocalStoreChat,
  type LocalStoreChat,
  type LocalStoreChatChrome,
} from './localStore';

// Conversations were once kept in the snapshot store as ``chat:<session>``
// records (docs/plans/web-ui-local-cache.md). Nothing reads or writes them now,
// so the first reader named in a document deletes every one of them, whoever
// wrote it; prefetch refills the message store with the recent ones.
const LEGACY_CHAT_PREFIX = 'chat:';
let legacyChatsDeleted = false;
const deleteLegacyChats = (reader: string | null) => {
  if (!reader || legacyChatsDeleted) return;
  legacyChatsDeleted = true;
  void pruneLocalSnapshots(LEGACY_CHAT_PREFIX, 0);
};
subscribeLocalSnapshotPrincipal(deleteLegacyChats);
deleteLegacyChats(getLocalSnapshotPrincipal());

export type ChatSnapshot = {
  session: WorkbenchSession;
  messages: WorkbenchMessage[];
  next_before_id: string | null;
  agents: VibeAgentBrief[];
  default_agent_name: string | null;
  can_chat: boolean;
  chat_message_font_size: number | null;
};

const isAgent = (value: unknown): value is VibeAgentBrief =>
  typeof value === 'object' && value !== null && typeof (value as { name?: unknown }).name === 'string';

// A cached snapshot can come from a chat closed mid-rewrite; never reopen days
// later stuck in "Rewriting…" with locked buttons while waiting for bootstrap.
function clearStoredRevising(messages: WorkbenchMessage[]): WorkbenchMessage[] {
  let changed = false;
  const cleaned = messages.map((row) => {
    if (typeof row.revising === 'string' && row.revising.length > 0) {
      changed = true;
      return { ...row, revising: null };
    }
    return row;
  });
  return changed ? cleaned : messages;
}

function snapshotOf(chat: LocalStoreChat | null): ChatSnapshot | null {
  if (!chat) return null;
  return {
    session: chat.session,
    messages: clearStoredRevising(chat.messages),
    next_before_id: chat.next_before_id,
    agents: chat.chrome.agents.filter(isAgent),
    default_agent_name: chat.chrome.default_agent_name,
    can_chat: chat.chrome.can_chat,
    chat_message_font_size: chat.chrome.chat_message_font_size,
  };
}

/** The conversation for the current reader, from memory: synchronous, so a chat
 *  can paint it in the commit that opens it. Null when this document does not
 *  hold it. */
export function knownChatSnapshot(sessionId: string): ChatSnapshot | null {
  return snapshotOf(knownLocalStoreChat(sessionId));
}

/** The stored conversation for the current reader, or null. */
export async function readChatSnapshot(sessionId: string): Promise<ChatSnapshot | null> {
  return snapshotOf(await readLocalStoreChat(sessionId));
}

const fontSizeOf = (config: unknown): number | null => {
  const size = (config as { ui?: { chat_message_font_size?: unknown } } | null)?.ui?.chat_message_font_size;
  return typeof size === 'number' && Number.isFinite(size) ? size : null;
};

/** What a bootstrap says around its transcript, as the store keeps it. */
export function chatChromeFromBootstrap(bootstrap: WorkbenchSessionBootstrap): LocalStoreChatChrome {
  return {
    agents: Array.isArray(bootstrap.agents) ? bootstrap.agents : [],
    default_agent_name: bootstrap.default_agent_name ?? null,
    can_chat: Boolean(bootstrap.capabilities?.can_chat),
    chat_message_font_size: fontSizeOf(bootstrap.config),
  };
}
