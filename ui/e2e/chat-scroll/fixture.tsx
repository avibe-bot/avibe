// The shipped ChatPage, inside the shipped phone AppShell, on a long
// conversation served from memory: the bootstrap holds the newest 50 rows, and
// each older page arrives after `delay` ms, as the server pages it. A live row
// can be pushed over the event stream. No request leaves the page.
//
// Query: count (rows of history, 400), delay (older-page latency in ms, 300),
// activity=1 (execution-process chips), images=0 (no images), boot (bootstrap
// latency in ms, 0), reader=local (keep the local chat snapshot, so a reload
// paints the cached window first), inbox=1 (the Inbox lists the chat with its
// newest reply, so an uncached open draws the skeleton and that reply first),
// sendDelay (ms the server takes to answer a sent message, 150), send=fail (it
// refuses every send), records=1 (an execution-process group's rows load with the
// steps it took, else it has none), activityDelay (ms a group's rows take to load,
// 0), recordsRepeat (a group's rows are its steps that many times over, so they
// take long to render when they land, 1), msg (opens the chat at that message, as
// a link to it does), failThumb=1 (registers a failing thumbnail override at
// `/api/media/<token>/thumb` alongside `/api/media/<token>`).
// harnessTail (the newest N rows are Harness inputs), entry=inbox (start on the Inbox page; the
// lab chat's card is there, `cardLag` rows behind the newest message), running=1 (a turn is
// running at the start), liveBootstrap=1 (the bootstrap holds the newest rows of `history` as it is
// now), showPage=1 (the lab chat's remembered view is its Show Page), unread, aroundDelay,
// summaryDelay (ms the list of settled groups takes to load, so their chips land after the rows) and
// summaryHold=1 (that list waits for `__scrollLab.releaseSummary()`), bootHold=1 (the bootstrap waits for
// `__scrollLab.releaseBoot()`), quote=1 (the newest message shows the message it answers, which its Inbox row
// does not say), fontSize (the instance's message size, which the bootstrap brings).
// `window.__realRows` (set by an init script before the page loads) replaces the generated
// conversation with rows read from a real Session's table.
import '../../design/shell/storage';

import { useCallback, useEffect, useMemo, useState, type ReactNode } from 'react';
import { createRoot } from 'react-dom/client';
import { Route, Routes, useNavigate } from 'react-router-dom';
import { AppShell } from '@/components/AppShell';
import { ChatPage } from '@/components/workbench/ChatPage';
import { InboxPage } from '@/components/workbench/InboxPage';

import i18n from '../../src/i18n';
import '../../src/index.css';
import type { WorkbenchMessage } from '../../src/context/ApiContext';
import { InstanceAuthorizationProvider } from '../../src/context/InstanceAuthorizationProvider';
import { normalizeSessionInfo } from '../../src/lib/sessionInfo';
import { useWorkbenchInbox, WorkbenchInboxContext } from '../../src/context/WorkbenchInboxContext';
import { setLocalSnapshotPrincipal } from '../../src/lib/localSnapshots';
import { DesignShell } from '../../design/shell/DesignShell';
import { apiResponses, demoProjects } from '../../design/shell/fixtures';
import { designNetwork, installDesignNetwork } from '../../design/shell/network';
import { chatFixtures, chatPhone, idleTurn, runningTurn } from '../../design/frames/chat/fixtures';

import { LAB_SESSION_ID, activityGroups, activityRecords, conversation, messageAt } from './conversation';
import { installScrollRecorder, type ScrollLab } from './recorder';

const params = new URLSearchParams(window.location.search);
const count = Number(params.get('count') ?? 400);
const delay = Number(params.get('delay') ?? 300);
const activity = params.get('activity') === '1';
const images = params.get('images') !== '0';
const boot = Number(params.get('boot') ?? 0);
const reader = params.get('reader');
const inbox = params.get('inbox') === '1';
const sendDelay = Number(params.get('sendDelay') ?? 150);
const sendFails = params.get('send') === 'fail';
const records = params.get('records') === '1';
const activityDelay = Number(params.get('activityDelay') ?? 0);
const summaryDelay = Math.max(0, Number(params.get('summaryDelay') ?? 0));
// summaryHold=1: the list of settled groups waits until the lab calls `releaseSummary()`.
let releaseSummary: () => void = () => {};
const summaryHeld = params.get('summaryHold') === '1' ? new Promise<void>((resolve) => { releaseSummary = resolve; }) : null;
let releaseBoot = () => {};
const bootHeld = params.get('bootHold') === '1' ? new Promise<void>((resolve) => { releaseBoot = resolve; }) : null;
const answersEarlier = params.get('quote') === '1';
const recordsRepeat = Math.max(1, Number(params.get('recordsRepeat') ?? 1));
const initialUnreadCount = Math.max(0, Number(params.get('unread') ?? 0));
const aroundDelay = Math.max(0, Number(params.get('aroundDelay') ?? 0));
const longReply = params.get('longReply') === '1';
const shortReplies = params.get('short') === '1';
const viewerMode = params.get('viewer') === '1';
const failThumb = params.get('failThumb') === '1';
const showPageOpen = params.get('showPage') === '1';
const entryInbox = params.get('entry') === 'inbox';
const cardLag = Math.max(0, Number(params.get('cardLag') ?? 0));
const liveBootstrap = params.get('liveBootstrap') === '1';
const harnessTail = Math.max(0, Number(params.get('harnessTail') ?? 0));
const reviseLatest = params.get('reviseLatest') === '1';
const themeParam = params.get('theme') === 'dark' ? 'dark' : 'light';
// Its conversation is Chinese, and so is the page around it unless a spec asks for another language: nobody here
// owns the Avibe, so the page would keep the browser's (AppShell).
const langParam = params.get('lang') ?? 'zh';
const sessionTitleParam = params.get('sessionTitle');
const botNameParam = params.get('botName');
const botEmojiParam = params.get('botEmoji') ?? '⛵';
document.documentElement.dataset.theme = themeParam;
if (themeParam === 'dark') document.documentElement.classList.add('dark');
else document.documentElement.classList.remove('dark');

const realRows = (window as unknown as { __realRows?: Array<Record<string, string | null>> }).__realRows;
const parseJson = (raw: string | null | undefined) => { try { return raw ? JSON.parse(raw) : {}; } catch { return {}; } };
const history = (realRows ? realRows.map((r) => ({
  id: r.id, scope_id: r.scope_id, session_id: LAB_SESSION_ID, platform: r.platform, author: r.author, type: r.type, source: r.source,
  author_id: r.author_id, author_name: r.author_name, native_message_id: r.native_message_id, parent_native_message_id: null,
  text: r.content_text ?? '', content: parseJson(r.content_json), metadata: parseJson(r.metadata_json),
  created_at: r.created_at, updated_at: r.updated_at, delivered_at: r.delivered_at, read_at: r.read_at,
}) as unknown as WorkbenchMessage) : conversation(count)).map((message, index, all) => {
  if (harnessTail > 0 && index >= all.length - harnessTail) {
    return {
      ...message,
      author: 'harness' as const,
      type: 'harness',
      source: 'harness',
      author_id: null,
      author_name: 'watch',
      text: `Watch fired ${index}: nothing new.`,
    } as WorkbenchMessage;
  }
  const text = images ? message.text : message.text.replace(/!\[[^\]]*\]\([^)]*\)/g, '(chart)');
  if (shortReplies) {
    return {
      ...message,
      author: index >= all.length - initialUnreadCount ? ('agent' as const) : message.author,
      type: index >= all.length - initialUnreadCount ? 'result' : message.type,
      text: `Short message #${index + 1}.`,
    };
  }
  if (longReply && index === all.length - 1) {
    const paragraphs = Array.from(
      { length: 28 },
      (_, p) => `Paragraph ${p + 1}: Detailed regression analysis covering layout geometry, viewport height, and scroll stability across repeated device opens.`,
    ).join('\n\n');
    return { ...message, author: 'agent' as const, type: 'result', text: `**Long single unread reply**\n\n${paragraphs}` };
  }
  return { ...message, text };
});
if (answersEarlier) {
  const asked = history[history.length - 6];
  history[history.length - 1].quote = {
    message_id: asked.id, number: null, author: 'user', author_name: null, at: asked.created_at, state: 'ok', text: 'The question this one answers', answers: true,
  };
}
const PAGE = 50;
const tail = history.slice(-PAGE);
const initialGroups = activity ? activityGroups(history, records) : [];
const initialFirstUnreadId = initialUnreadCount > 0 && history.length > 0
  ? history[Math.max(0, history.length - initialUnreadCount)].id
  : null;
let serverUnreadCount = initialUnreadCount;
let serverFirstUnreadId = initialFirstUnreadId;
let markReadCalls = 0;
let aroundReads = 0;
const sentMessagePayloads: Array<{ text?: string; metadata?: Record<string, unknown> }> = [];

installDesignNetwork();

const base = `/api/sessions/${LAB_SESSION_ID}`;
const SECOND_SESSION_ID = 'sesscrolllab02';
const secondBase = `/api/sessions/${SECOND_SESSION_ID}`;
const secondHistory = conversation(Math.min(count, 120)).map((message, index) => ({
  ...message,
  id: `msg2_${String(index + 1).padStart(5, '0')}`,
  session_id: SECOND_SESSION_ID,
  text: images
    ? message.text.replace(/\/api\/media\/lab-img-(\d+)/g, '/api/media/lab2-img-$1')
    : message.text.replace(/!\[[^\]]*\]\([^)]*\)/g, '(chart)'),
}));
const secondTail = secondHistory.slice(-PAGE);
const latest = (() => { let i = history.length - 1 - cardLag; while (i > 0 && history[i].author !== 'agent') i -= 1; return history[Math.max(0, i)]; })();
const labBot = botNameParam
  ? {
      handle: 'lab-bot',
      display_name: botNameParam,
      role: langParam === 'en' ? 'Release partner' : '发版协作者',
      session_id: LAB_SESSION_ID,
      builtin: false,
      avatar: { kind: 'emoji' as const, emoji: botEmojiParam, hue: 165 },
      agent_name: 'vibey',
      hide_details: false,
    }
  : null;
const fixtures = chatFixtures({
  session: { id: LAB_SESSION_ID, title: botNameParam ?? sessionTitleParam ?? 'Scroll lab' },
  extra: {
    ...(labBot ? { bots: [labBot] } : {}),
    ...((inbox || entryInbox)
      ? {
          projects: demoProjects,
          inboxSessions: [{
            session_id: LAB_SESSION_ID,
            scope_id: latest.scope_id,
            project_id: 'proj_avibe',
            project_name: 'avibe',
            title: botNameParam ?? sessionTitleParam ?? 'Scroll lab',
            last_activity_at: latest.created_at,
            last_message_author: latest.author === 'agent' ? 'agent' : 'user',
           
            preview_message_id: latest.id,
            preview_text: latest.text,
            preview_at: latest.created_at,
            unread_count: viewerMode ? 0 : initialUnreadCount,
            unread: !viewerMode && initialUnreadCount > 0,
          }],
          unreadBySession: !viewerMode && initialUnreadCount > 0 ? { [LAB_SESSION_ID]: initialUnreadCount } : {},
        }
      : (!viewerMode && initialUnreadCount > 0
          ? { unreadBySession: { [LAB_SESSION_ID]: initialUnreadCount } }
          : {})),
  },
  messages: tail,
  unreadCount: viewerMode ? 0 : initialUnreadCount,
  firstUnreadMessageId: viewerMode ? null : initialFirstUnreadId,
  ui: { show_agent_activity: activity, ...(params.get('fontSize') ? { chat_message_font_size: Number(params.get('fontSize')) } : {}) },
  activity: initialGroups,
  // Each chart is a distinct image the page has not measured yet.
  api: Object.fromEntries(
    history.filter((m) => m.text.includes('/api/media/')).flatMap((m) => {
      const token = /\/api\/media\/([\w-]+)/.exec(m.text)![1];
      return [
        [`/api/media/${token}`, `/lab-media/${token}.svg`],
        ...(failThumb ? [[`/api/media/${token}/thumb`, `/lab-media/${token}-thumb-fail.svg`]] : []),
      ];
    }),
  ),
});
const responses = apiResponses(fixtures);
const bootstrap = responses[`${base}/bootstrap`] as Record<string, unknown>;
responses[`${base}/bootstrap`] = {
  ...bootstrap,
  capabilities: { can_chat: !viewerMode },
  next_before_id: history.length > PAGE ? tail[0].id : null,
};
responses[base] = {
  ...(responses[base] as Record<string, unknown>),
  capabilities: { can_chat: !viewerMode },
};
const secondFixtures = chatFixtures({
  session: { id: SECOND_SESSION_ID, title: 'Scroll lab 2' },
  messages: secondTail,
  ui: { show_agent_activity: activity },
  activity: activity ? activityGroups(secondHistory, records) : [],
  api: Object.fromEntries(
    secondHistory.filter((m) => m.text.includes('/api/media/')).map((m) => {
      const token = /\/api\/media\/([\w-]+)/.exec(m.text)![1];
      return [`/api/media/${token}`, `/lab-media/${token}.svg`];
    }),
  ),
});
const secondResponses = apiResponses(secondFixtures);
const secondBootstrap = secondResponses[`${secondBase}/bootstrap`] as Record<string, unknown>;
responses[`${secondBase}/bootstrap`] = { ...secondBootstrap, next_before_id: secondHistory.length > PAGE ? secondTail[0].id : null };
responses[secondBase] = secondResponses[secondBase];
responses[`${secondBase}/turn-state`] = idleTurn;
responses[`${secondBase}/activity`] = secondResponses[`${secondBase}/activity`];
responses[`/api/show-pages/${SECOND_SESSION_ID}/access`] = secondResponses[`/api/show-pages/${SECOND_SESSION_ID}/access`];
for (const [k, v] of Object.entries(secondResponses)) {
  if (k.startsWith('/api/media/')) responses[k] = v;
}
responses[`/api/show-pages/${LAB_SESSION_ID}/ensure`] = { ok: true, existed: true, visibility: 'private' };
if (showPageOpen) window.localStorage.setItem('avibe.chat.show-page-sessions.v1', JSON.stringify([LAB_SESSION_ID]));
designNetwork.setResponses(responses);

// The turn as the server has it: what `/turn-state` and the bootstrap report always agree with the turn
// events the lab sends (`turn`), as on a real server, so the page's own reconciliation (it reads
// `/turn-state` on an interval while the stream is not known to be connected) confirms a running turn instead
// of ending it.
function setTurnState(running: boolean) {
  const state = running ? runningTurn : idleTurn;
  responses[`${base}/turn-state`] = state;
  responses[`${base}/bootstrap`] = { ...(responses[`${base}/bootstrap`] as Record<string, unknown>), turn_state: state };
}
setTurnState(params.get('running') === '1');
/** How often the page has asked for `/turn-state` (each reconciliation asks once). */
let turnStateReads = 0;

let loads = 0;
const json = (body: unknown) => new Response(JSON.stringify(body), { status: 200, headers: { 'content-type': 'application/json' } });
const designFetch = window.fetch;
window.fetch = async (input: RequestInfo | URL, init?: RequestInit) => {
  const url = new URL(typeof input === 'string' ? input : input instanceof URL ? input.href : input.url, window.location.href);
  if ((url.pathname === `${base}/bootstrap` || url.pathname === `${secondBase}/bootstrap`) && boot > 0) {
    await new Promise((resolve) => setTimeout(resolve, boot));
  }
  if (url.pathname === `${base}/bootstrap`) {
    if (bootHeld) await bootHeld;
    const basePayload = responses[`${base}/bootstrap`] as Record<string, unknown>;
    const liveTail = liveBootstrap ? history.slice(-PAGE) : null;
    return json({
      ...basePayload,
      ...(liveTail ? { messages: liveTail, next_before_id: history.length > PAGE ? liveTail[0].id : null } : {}),
      unread_count: viewerMode ? 0 : serverUnreadCount,
      first_unread_message_id: viewerMode ? null : serverFirstUnreadId,
    });
  }
  if (url.pathname === `${base}/mark-read` && (init?.method ?? 'GET').toUpperCase() === 'POST') {
    markReadCalls += 1;
    serverUnreadCount = 0;
    serverFirstUnreadId = null;
    return json({ updated: 1, unread_counts: {}, unread_by_session: {} });
  }
  if (url.pathname === `${base}/turn-state`) turnStateReads += 1;
  if (url.pathname === `${base}/messages` && (init?.method ?? 'GET').toUpperCase() === 'POST') {
    // A sent message: the server's row for it, or a refusal.
    await new Promise((resolve) => setTimeout(resolve, sendDelay));
    if (sendFails) return new Response(JSON.stringify({ error: 'The agent is not available.' }), { status: 503, headers: { 'content-type': 'application/json' } });
    const sent = JSON.parse(String(init?.body ?? '{}')) as { text?: string; metadata?: Record<string, unknown> };
    sentMessagePayloads.push(sent);
    const row = { ...messageAt(history.length), author: 'user', type: 'user', source: 'user', author_id: 'local', id: `msg_sent_${history.length}`, text: sent.text ?? '', metadata: sent.metadata ?? {} } as WorkbenchMessage;
    history.push(row);
    return json(row);
  }
  // One settled group's rows, read when its chip opens.
  if (url.pathname === `${base}/activity` && url.searchParams.has('group_id')) {
    const group = [...initialGroups, ...settledGroups].find(({ id }) => id === url.searchParams.get('group_id'));
    if (activityDelay > 0) await new Promise((resolve) => setTimeout(resolve, activityDelay));
    const rows = records ? Array.from({ length: recordsRepeat }, (_, round) => activityRecords(group!).map((row) => ({ ...row, id: `${row.id}_${round}` }))).flat() : [];
    return json(group ? { ...group, rows } : {});
  }
  // The settled execution-process groups, as the server has them now.
  if (url.pathname === `${base}/activity` && !url.searchParams.has('group_id')) {
    if (summaryDelay > 0) await new Promise((resolve) => setTimeout(resolve, summaryDelay));
    if (summaryHeld) await summaryHeld;
    // As the server lists them: summaries, whose rows are read when a chip opens.
    return json({ groups: [...initialGroups, ...settledGroups].map(({ rows: _rows, ...summary }) => summary) });
  }
  if (url.pathname !== `${base}/messages`) return designFetch(input, init);
  const around = url.searchParams.get('around_id');
  const limit = Number(url.searchParams.get('limit') ?? PAGE);
  if (around) {
    aroundReads += 1;
    if (aroundDelay > 0) await new Promise((resolve) => setTimeout(resolve, aroundDelay));
    const idx = history.findIndex((m) => m.id === around);
    if (idx < 0) return json({ messages: [], next_after_id: null, next_before_id: null });
    const half = Math.floor(limit / 2);
    const start = Math.max(0, idx - half);
    const end = Math.min(history.length, start + limit);
    return json({
      messages: history.slice(start, end),
      next_before_id: start > 0 ? history[start].id : null,
      next_after_id: end < history.length ? history[end - 1].id : null,
    });
  }
  const before = url.searchParams.get('before_id');
  const end = before && !url.searchParams.has('tail') ? history.findIndex((m) => m.id === before) : history.length;
  const start = Math.max(0, end - limit);
  if (before) {
    loads += 1;
    document.body.dataset.loads = String(loads);
    await new Promise((resolve) => setTimeout(resolve, delay));
  }
  return json({ messages: history.slice(start, end), next_after_id: null, next_before_id: start > 0 ? history[start].id : null });
};

// The event stream: open, silent until the lab pushes a row.
class LabEventSource extends EventTarget {
  static live = new Set<LabEventSource>();
  readonly CONNECTING = 0;
  readonly OPEN = 1;
  readonly CLOSED = 2;
  readyState = 1;
  readonly withCredentials = false;
  onopen = null;
  onmessage = null;
  onerror = null;
  readonly url: string;
  constructor(url: string) {
    super();
    this.url = url;
    LabEventSource.live.add(this);
  }
  close() {
    this.readyState = 2;
    LabEventSource.live.delete(this);
  }
}
window.EventSource = LabEventSource as unknown as typeof EventSource;

declare global {
  interface Window {
    __scrollLab: ScrollLab & {
      /** A row over the event stream: the next one of the conversation, or one by `author`. */
      push(text?: string, author?: 'user' | 'agent'): WorkbenchMessage;
      /** A turn starting or ending over the event stream; `/turn-state` and the bootstrap report it from then on. */
      turn(phase: 'start' | 'end'): void;
      /** How often the page has asked for `/turn-state` so far. */
      turnStateReads(): number;
      /** A row the conversation already has, changed over the event stream (its text replaced). */
      update(id: string, text: string): WorkbenchMessage;
      /** A row the conversation already has, patched with arbitrary fields over the event stream (`message.updated`). */
      updateRow(id: string, patch: Partial<WorkbenchMessage>): WorkbenchMessage;
      /** Payloads sent via POST /messages in this session. */
      sentMessages(): Array<{ text?: string; metadata?: Record<string, unknown> }>;
      /** Any row over the event stream: the next one of the conversation with `fields` over it. A live
       *  activity row (a tool call, the agent's narration) is not stored with the conversation. */
      arrive(fields: Partial<WorkbenchMessage>): WorkbenchMessage;
      /** A row the server stores while the stream misses it: only a read brings it. */
      miss(fields?: Partial<WorkbenchMessage>): WorkbenchMessage;
      /** The stream comes back after a gap (its `connected` frame): the page catches up with a read. */
      reconnect(): void;
      /** The turn that wrote `replyId` leaves a settled execution-process group above it. */
      settle(replyId: string): void;
      /** The list of settled groups, held by `summaryHold=1`, goes out. */
      releaseSummary(): void;
      /** Lets the held bootstrap answer (`bootHold=1`). */
      releaseBoot: () => void;
      /** Navigate inside the router (e.g. switch to another chat while Transcript stays mounted). */
      navigate(to: string): void;
      /** How many times POST /mark-read ran for the lab session. */
      markReadCount(): number;
      /** How many around_id fetches ran for the lab session. */
      aroundReads(): number;
      /** Initial unread badge count seeded for the lab session. */
      badgeCount(): number;
      /** Initial first unread message id seeded for the lab session. */
      firstUnreadId(): string | null;
      history: WorkbenchMessage[];
    };
  }
}

if (reader) setLocalSnapshotPrincipal(reader);
const recorder = installScrollRecorder();
const settledGroups: ReturnType<typeof activityGroups> = [];
let activityRows = 0;
let subscription = 1;
const deliver = (row: WorkbenchMessage) => {
  for (const source of LabEventSource.live) {
    source.dispatchEvent(new MessageEvent('message.new', { data: JSON.stringify({ type: 'message.new', data: row }) }));
  }
};
let navigateTo: ((to: string) => void) | null = null;
export function NavigationBridge() {
  const navigate = useNavigate();
  useEffect(() => {
    navigateTo = (to: string) => navigate(to);
    return () => { navigateTo = null; };
  }, [navigate]);
  return null;
}

window.__scrollLab = Object.assign(recorder, {
  history,
  releaseSummary() {
    releaseSummary();
  },
  releaseBoot() {
    releaseBoot();
  },
  navigate(to: string) {
    navigateTo?.(to);
  },
  markReadCount() {
    return markReadCalls;
  },
  aroundReads() {
    return aroundReads;
  },
  badgeCount() {
    return viewerMode ? 0 : initialUnreadCount;
  },
  firstUnreadId() {
    return viewerMode ? null : initialFirstUnreadId;
  },
  push(text?: string, author?: 'user' | 'agent') {
    const next = messageAt(history.length);
    const by = author === 'user'
      ? { author: 'user', type: 'user', source: 'user', author_id: 'local' }
      : author === 'agent' ? { author: 'agent', type: 'result', source: 'agent', author_id: null } : {};
    const row = { ...next, ...by, ...(text ? { text } : {}) } as WorkbenchMessage;
    history.push(row);
    deliver(row);
    return row;
  },
  arrive(fields: Partial<WorkbenchMessage>) {
    const transient = fields.type === 'tool_call' || fields.type === 'assistant';
    const row = { ...messageAt(history.length), ...(transient ? { id: `act_${(activityRows += 1)}` } : {}), ...fields } as WorkbenchMessage;
    if (!transient) history.push(row);
    deliver(row);
    return row;
  },
  miss(fields: Partial<WorkbenchMessage> = {}) {
    const row = { ...messageAt(history.length), ...fields } as WorkbenchMessage;
    history.push(row);
    return row;
  },
  reconnect() {
    subscription += 1;
    for (const source of LabEventSource.live) {
      source.dispatchEvent(new MessageEvent('connected', { data: JSON.stringify({ sub_id: subscription }) }));
    }
  },
  settle(replyId: string) {
    const reply = history.find((row) => row.id === replyId)!;
    settledGroups.push({
      id: `grp_live_${replyId}`,
      anchor_message_id: replyId,
      anchor_position: 'before',
      open: false,
      status: 'done',
      steps: 2,
      duration_ms: 9_000,
      started_at: reply.created_at,
      rows: [],
    } as (typeof settledGroups)[number]);
  },
  turnStateReads: () => turnStateReads,
  turn(phase: 'start' | 'end') {
    // The server's state changes first, then it says so.
    setTurnState(phase === 'start');
    for (const source of LabEventSource.live) {
      source.dispatchEvent(new MessageEvent(`turn.${phase}`, { data: JSON.stringify({ type: `turn.${phase}`, data: { session_id: LAB_SESSION_ID } }) }));
    }
  },
  update(id: string, text: string) {
    const index = history.findIndex((row) => row.id === id);
    const row = { ...history[index], text } as WorkbenchMessage;
    history[index] = row;
    for (const source of LabEventSource.live) {
      source.dispatchEvent(new MessageEvent('message.updated', { data: JSON.stringify({ type: 'message.updated', data: row }) }));
    }
    return row;
  },
  updateRow(id: string, patch: Partial<WorkbenchMessage>) {
    const index = history.findIndex((row) => row.id === id);
    const row = { ...history[index], ...patch } as WorkbenchMessage;
    history[index] = row;
    for (const source of LabEventSource.live) {
      source.dispatchEvent(new MessageEvent('message.updated', { data: JSON.stringify({ type: 'message.updated', data: row }) }));
    }
    return row;
  },
  sentMessages() {
    return sentMessagePayloads.slice();
  },
});

// record=1: record from the first frame, to see how the chat opens.
if (params.get('record') === '1') recorder.start();

const routeSearch = new URLSearchParams();
if (params.get('msg')) routeSearch.set('msg', params.get('msg')!);
if (params.get('from')) routeSearch.set('from', params.get('from')!);
const routeQuery = routeSearch.toString();

function LiveInboxBridge({ children }: { children: ReactNode }) {
  const baseInbox = useWorkbenchInbox({ feed: false });
  const [unreadMap, setUnreadMap] = useState<Record<string, number>>(() => ({ ...baseInbox.unreadBySession }));
  const markRead = useCallback(async (sid: string) => {
    const res = await window.fetch(`/api/sessions/${encodeURIComponent(sid)}/mark-read`, {
      method: 'POST',
      headers: { 'content-type': 'application/json' },
      body: '{}',
    });
    if (!res.ok) return false;
    setUnreadMap((prev) => {
      if (!(sid in prev)) return prev;
      const next = { ...prev };
      delete next[sid];
      return next;
    });
    return true;
  }, []);
  const value = useMemo(
    () => ({ ...baseInbox, unreadBySession: unreadMap, markRead }),
    [baseInbox, unreadMap, markRead],
  );
  return <WorkbenchInboxContext.Provider value={value}>{children}</WorkbenchInboxContext.Provider>;
}

const InboxPhone = () => (
  <Routes>
    <Route element={<AppShell />}>
      <Route path="/inbox" element={<InboxPage onOpenSearch={() => undefined} />} />
      <Route path="/chat/:sessionId" element={<ChatPage />} />
    </Route>
  </Routes>
);
const Phone = entryInbox ? InboxPhone : chatPhone;
const reviseSessionInfo = reviseLatest
  ? normalizeSessionInfo({ remote: false, revise_latest: true })
  : null;
const content = (
  <LiveInboxBridge>
    <NavigationBridge />
    <Phone />
  </LiveInboxBridge>
);
const mountApp = () => {
  createRoot(document.getElementById('root')!).render(
    <div className="h-dvh">
      <DesignShell
        fixtures={fixtures}
        theme={themeParam}
        route={entryInbox ? '/inbox' : `/chat/${LAB_SESSION_ID}${routeQuery ? `?${routeQuery}` : ''}`}
      >
        {reviseSessionInfo ? (
          <InstanceAuthorizationProvider session={reviseSessionInfo}>{content}</InstanceAuthorizationProvider>
        ) : (
          content
        )}
      </DesignShell>
    </div>,
  );
};
void i18n.changeLanguage(langParam).then(mountApp);
