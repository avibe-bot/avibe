#!/usr/bin/env node
/**
 * Parameterized real-finger iOS Simulator probe & proxy server.
 *
 * - Proxies one or more Vite dev servers (`targets`), injecting a read-only
 *   pointer/touch/scroll/style telemetry client (`/__probe/client.js`) into HTML
 *   pages without altering product code or styles.
 * - Optional per-target stateful API mocks (`mockMode: "topic-swipe"` mirrors
 *   `ui/e2e/workbench-general/topic-row-swipe.spec.ts` + `support.ts`, including
 *   live SSE `/api/events` for instant Undo restore).
 * - Serves `/__entry` and `/__forward_page` on the same origin so both Safari
 *   and WKWebView (`allowsBackForwardNavigationGestures`) can be tested with
 *   real same-origin Back and Forward history items.
 * - Exposes a host control API (`controlPort`) for XCUITest (`FingerSwipeUITests`)
 *   to fetch the parameterized test plan, open URLs in Mobile Safari via `simctl`,
 *   run read-only DOM geometry/event queries, capture mid-hold framebuffer
 *   screenshots via `xcrun simctl io ... screenshot` while the finger is down,
 *   and write structured results (`results.jsonl`, `summary.json`, `summary.md`).
 */
import http from 'node:http';
import fs from 'node:fs';
import path from 'node:path';
import { execFile } from 'node:child_process';

function parseArgs(argv) {
  const out = {};
  for (let i = 2; i < argv.length; i += 1) {
    const a = argv[i];
    if (a.startsWith('--')) {
      out[a.slice(2)] = argv[i + 1];
      i += 1;
    }
  }
  return out;
}

const args = parseArgs(process.argv);
if (!args.config) {
  console.error('Usage: finger_harness_server.mjs --config <plan.json>');
  process.exit(2);
}

const config = JSON.parse(fs.readFileSync(args.config, 'utf8'));
const simulatorId = args.simulator || config.simulatorId || process.env.SIMULATOR_ID || 'booted';
const outDir = path.resolve(args.out || config.outDir || './finger-artifacts');
const shotsDir = path.join(outDir, 'shots');
fs.mkdirSync(shotsDir, { recursive: true });

const controlPort = Number(config.controlPort || 4190);
const targets = config.targets || [];

// Per-token state shared across all proxy ports and the control server.
const sessions = new Map();
function getSession(token) {
  let s = sessions.get(token);
  if (!s) {
    s = {
      token,
      ready: false,
      lastSeenAt: 0,
      backNavigated: false,
      backAt: null,
      backWaitRes: null,
      backResumePending: false,
      forwardNavigated: false,
      forwardAt: null,
      live: null,
      liveHistory: [],
      pendingCmds: [],
      pollRes: null,
      inflight: new Map(),
      duringCapture: null,
    };
    sessions.set(token, s);
  }
  return s;
}

function readBody(req) {
  return new Promise((resolve, reject) => {
    const chunks = [];
    req.on('data', (c) => chunks.push(c));
    req.on('end', () => resolve(Buffer.concat(chunks).toString('utf8')));
    req.on('error', reject);
  });
}

function sendJson(res, status, obj) {
  const body = JSON.stringify(obj);
  res.writeHead(status, {
    'content-type': 'application/json; charset=utf-8',
    'cache-control': 'no-store',
  });
  res.end(body);
}

function runSimctl(simArgs) {
  return new Promise((resolve, reject) => {
    execFile('xcrun', ['simctl', ...simArgs], { timeout: 45000 }, (err, stdout, stderr) => {
      if (err) {
        reject(new Error(`simctl ${simArgs.join(' ')} failed: ${err.message} ${stderr}`));
      } else {
        resolve({ stdout, stderr });
      }
    });
  });
}

async function takeScreenshot(name) {
  const safe = name.replace(/[^A-Za-z0-9._-]+/g, '_');
  const filePath = path.join(shotsDir, `${safe}.png`);
  const t0 = Date.now();
  await runSimctl(['io', simulatorId, 'screenshot', filePath]);
  return { filePath, name: safe, takenAt: t0, elapsedMs: Date.now() - t0 };
}

function dispatchNextCmd(session) {
  if (!session.pollRes || session.pendingCmds.length === 0) return;
  const res = session.pollRes;
  session.pollRes = null;
  const cmd = session.pendingCmds.shift();
  sendJson(res, 200, { cmd });
}

function sendCommandToPage(token, cmd, timeoutMs = 12000) {
  const session = getSession(token);
  const id = `cmd_${Date.now()}_${Math.random().toString(36).slice(2, 8)}`;
  return new Promise((resolve, reject) => {
    const timer = setTimeout(() => {
      session.inflight.delete(id);
      reject(new Error(`Page command ${cmd.type} timed out after ${timeoutMs}ms (token=${token}, ready=${session.ready})`));
    }, timeoutMs);
    session.inflight.set(id, {
      resolve: (val) => {
        clearTimeout(timer);
        resolve(val);
      },
      reject: (err) => {
        clearTimeout(timer);
        reject(err);
      },
    });
    session.pendingCmds.push({ id, ...cmd });
    dispatchNextCmd(session);
  });
}

// ---------------------------------------------------------------------------
// Stateful mock backend for `mockMode: "topic-swipe"` (PR #6681 /projects)
// Mirrors ui/e2e/workbench-general/topic-row-swipe.spec.ts + support.ts
// ---------------------------------------------------------------------------
function createTopicSwipeMock(lang = 'zh') {
  const now = new Date().toISOString();
  const makeRow = (id, title, opts = {}) => {
    const at = new Date(Date.now() - (opts.minutesAgo ?? 1) * 60_000).toISOString();
    const isPartner = opts.visibility !== 'foreground';
    return {
      id,
      scope_id: isPartner ? `avibe::topic::${id}` : `avibe::project::${opts.projectId ?? 'proj-1'}`,
      project_id: opts.projectId ?? null,
      title,
      agent_id: isPartner ? null : 'agent_vibey',
      agent_name: isPartner ? null : 'Vibey',
      agent_backend: isPartner ? null : 'vibey',
      agent_variant: null,
      model: null,
      reasoning_effort: null,
      status: 'active',
      visibility: opts.visibility ?? 'topic',
      pinned: false,
      agent_status: 'idle',
      workdir: '/fixture/work',
      native_session_id: isPartner ? null : `native_${id}`,
      created_at: at,
      updated_at: at,
      last_active_at: at,
      partner: isPartner ? (opts.partner ?? 'main') : null,
      sentence: opts.sentence === null ? null : { text: `Summary for ${title}`, message_id: `msg_${id}`, at },
      sorted_at: at,
      unread: 0,
      capabilities: opts.capabilities ?? { can_chat: true, can_move: true, can_edit: true },
    };
  };

  let allRows = [];
  let byId = new Map();
  let projects = [];
  let archived = new Set();
  let archiveCalls = [];
  let restoreCalls = [];
  let unreadBySession = {};
  let markedUnread = new Set();
  let markUnreadCalls = [];
  let markReadCalls = [];
  let pendingEvents = [];
  const sseClients = new Set();

  function reset() {
    // Place 5 writable rows first (partner topics + 1 ordinary chat for Archive) so ROOT_FIRST=5
    // renders both partner topics (「结束」) and an ordinary chat (「归档」) immediately without setup taps,
    // plus 12 projects below for >1500px scroll height.
    allRows = [
      makeRow('top_end_1', 'Friday release check', { visibility: 'topic', partner: 'main', minutesAgo: 1 }),
      makeRow('top_end_2', 'Weekly design notes', { visibility: 'topic', partner: 'main', minutesAgo: 2 }),
      makeRow('top_chat_1', 'Fix swipe gesture', { visibility: 'foreground', projectId: null, minutesAgo: 3 }),
      makeRow('top_fill_0', 'Follow-up topic 1', { visibility: 'topic', partner: 'main', minutesAgo: 4 }),
      makeRow('top_empty_1', 'Empty topic draft', { visibility: 'topic', partner: 'main', minutesAgo: 5, sentence: null }),
      makeRow('top_fill_1', 'Follow-up topic 2', { visibility: 'topic', partner: 'main', minutesAgo: 6 }),
      makeRow('top_fill_2', 'Follow-up topic 3', { visibility: 'topic', partner: 'main', minutesAgo: 7 }),
      makeRow('top_readonly_1', 'Shared readonly topic', {
        visibility: 'topic',
        partner: 'main',
        minutesAgo: 7,
        capabilities: { can_chat: false, can_move: false, can_edit: false },
      }),
      ...Array.from({ length: 17 }, (_, idx) =>
        makeRow(`top_fill_${idx + 3}`, `Follow-up topic ${idx + 4}`, {
          visibility: 'topic',
          partner: 'main',
          minutesAgo: idx + 8,
        }),
      ),
    ];
    byId = new Map(allRows.map((r) => [r.id, r]));
    // 12 projects (matching topic-row-swipe.spec.ts @ a02c067761) so /projects scrolls > 300px on iPhone
    // and provides real SortableProjectList items for the hold-to-drag finger proof.
    projects = Array.from({ length: 12 }, (_, idx) => ({
      id: `proj-${idx + 1}`,
      scope_id: `avibe::project::proj-${idx + 1}`,
      display_name: idx === 0 ? 'avibe' : `project-${idx + 1}`,
      folder_path: `/fixture/work/project-${idx + 1}`,
      created_at: '2026-01-01T00:00:00Z',
      last_active_at: now,
      archived: false,
      capabilities: { can_chat: true, has_folder: true },
      total: 0,
      unread: 0,
    }));
    archived = new Set();
    archiveCalls = [];
    restoreCalls = [];
    unreadBySession = {};
    markedUnread = new Set();
    markUnreadCalls = [];
    markReadCalls = [];
    pendingEvents = [];
  }
  reset();

  function categoryMap() {
    const out = {};
    for (const id of Object.keys(unreadBySession)) {
      const r = byId.get(id);
      out[id] = r && r.partner ? 'bot' : 'session';
    }
    return out;
  }

  function emitSse(chunk) {
    if (sseClients.size > 0) {
      for (const clientRes of [...sseClients]) {
        try {
          clientRes.write(chunk);
        } catch {
          sseClients.delete(clientRes);
        }
      }
    } else {
      pendingEvents.push(chunk);
    }
  }

  function stats() {
    return {
      archiveCalls: [...archiveCalls],
      restoreCalls: [...restoreCalls],
      archivedIds: [...archived],
      markUnreadCalls: [...markUnreadCalls],
      markReadCalls: [...markReadCalls],
      markedUnreadIds: [...markedUnread],
      unreadBySession: { ...unreadBySession },
    };
  }

  function handle(req, res, urlObj) {
    const p = urlObj.pathname;
    if (p === '/status') {
      sendJson(res, 200, { state: 'running' });
      return true;
    }
    if (!p.startsWith('/api/')) return false;

    if (p === '/api/session') {
      sendJson(res, 200, {
        remote: false,
        authenticated: true,
        authorization_state: 'current',
        instance_kind: 'personal',
        instance_role: 'owner',
        topic_list: true,
      });
      return true;
    }
    if (p === '/api/config') {
      sendJson(res, 200, {
        version: 'v2',
        setup_completed: false,
        capabilities: { model_hub: { enabled: true } },
        model_hub: { enabled: true },
        mode: 'local',
        setup_state: { needs_setup: false },
        platforms: { primary: 'slack', enabled: [] },
        runtime: {},
        agents: {
          codex: { enabled: true, cli_path: 'codex' },
          claude: { enabled: true, cli_path: 'claude' },
          opencode: { enabled: true, cli_path: 'opencode' },
        },
        agent: { default_cwd: '/fixture/work' },
        language: lang,
      });
      return true;
    }
    if (p === '/api/csrf-token') {
      sendJson(res, 200, { csrf_token: 'fixture' });
      return true;
    }
    if (p === '/api/bots') {
      sendJson(res, 200, {
        ok: true,
        bots: [{
          handle: 'main',
          display_name: '',
          avatar: { kind: 'mascot' },
          role: "The user's main Bot and first point of contact.",
          agent_name: 'main',
          session_id: 'ses_main',
          builtin: true,
        }],
      });
      return true;
    }
    if (p === '/api/agents' || p.startsWith('/api/agents/')) {
      sendJson(res, 200, {
        ok: true,
        agents: [
          { name: 'codex', backend: 'codex', enabled: true },
          { name: 'claude', backend: 'claude', enabled: true },
        ],
        default_agent_name: 'codex',
      });
      return true;
    }
    if (p === '/api/inbox' || p.startsWith('/api/inbox/')) {
      const total = Object.values(unreadBySession).reduce((a, b) => a + b, 0);
      sendJson(res, 200, {
        sessions: [],
        next_cursor: null,
        unread_by_session: { ...unreadBySession },
        category_by_session: categoryMap(),
        marked_unread: [...markedUnread],
        seen_by_session: {},
        unread_total: total,
        unread_sessions: Object.keys(unreadBySession).length,
      });
      return true;
    }
    if (p === '/api/notifications/preferences') {
      sendJson(res, 200, { ok: true, preferences: { enabled: true, bots: true, sessions: true } });
      return true;
    }
    if (p === '/api/home/preferences') {
      sendJson(res, 200, { ok: true, preferences: { setup_later_on: null, setup_not_needed: [], tip_hidden_on: null, tips_enabled: true } });
      return true;
    }
    if (p === '/api/remote-access/status') {
      sendJson(res, 200, { ok: true, enabled: true, paired: true, running: true });
      return true;
    }
    if (p === '/api/web-push/status') {
      sendJson(res, 200, { ok: true, configured: false, public_key: '', subscription_count: 0 });
      return true;
    }
    if (p.startsWith('/api/vault/requests')) {
      sendJson(res, 200, { ok: true, requests: [] });
      return true;
    }
    if (p.startsWith('/api/devices/requests/pending')) {
      sendJson(res, 200, { requests: [] });
      return true;
    }
    if (p.startsWith('/api/version')) {
      sendJson(res, 200, { current: '3.2.15', latest: '3.2.15', has_update: false, build: { kind: 'package' } });
      return true;
    }
    if (p === '/api/projects/order' && req.method === 'PUT') {
      readBody(req).then((raw) => {
        try {
          const body = JSON.parse(raw || '{}');
          const order = Array.isArray(body.order) ? body.order : [];
          const byProjId = new Map(projects.map((pr) => [pr.id, pr]));
          const next = [];
          for (const id of order) {
            if (byProjId.has(id)) {
              next.push(byProjId.get(id));
              byProjId.delete(id);
            }
          }
          for (const rest of byProjId.values()) next.push(rest);
          projects = next;
          sendJson(res, 200, { projects });
        } catch (err) {
          sendJson(res, 400, { error: String(err) });
        }
      });
      return true;
    }
    if (p === '/api/projects' || p.startsWith('/api/workbench/projects-bootstrap')) {
      sendJson(res, 200, {
        projects,
        sessions: {},
      });
      return true;
    }
    if (p === '/api/events') {
      res.writeHead(200, {
        'content-type': 'text/event-stream; charset=utf-8',
        'cache-control': 'no-cache',
        connection: 'keep-alive',
      });
      res.write('retry: 150\n\n: idle\n\n');
      if (pendingEvents.length > 0) {
        for (const chunk of pendingEvents.splice(0, pendingEvents.length)) {
          res.write(chunk);
        }
      }
      sseClients.add(res);
      const ping = setInterval(() => {
        try { res.write(': ping\n\n'); } catch { clearInterval(ping); sseClients.delete(res); }
      }, 10000);
      req.on('close', () => {
        clearInterval(ping);
        sseClients.delete(res);
      });
      return true;
    }
    if (p.startsWith('/api/topic-list/row/')) {
      const id = decodeURIComponent(p.slice('/api/topic-list/row/'.length));
      const row = byId.get(id);
      if (!row || archived.has(id)) {
        sendJson(res, 404, { error: 'not found' });
      } else {
        sendJson(res, 200, { row: { ...row, unread: unreadBySession[row.id] ?? 0 } });
      }
      return true;
    }
    if (p === '/api/topic-list') {
      const visible = allRows
        .filter((r) => !archived.has(r.id))
        .map((r) => ({ ...r, unread: unreadBySession[r.id] ?? 0 }));
      const totalUnread = visible.reduce((a, r) => a + (r.unread || 0), 0);
      sendJson(res, 200, {
        root: {
          rows: visible.slice(0, 30),
          next: null,
          unread_rest: 0,
          total: visible.length,
          unread: totalUnread,
        },
        projects,
        open: {},
        unread_projects: {},
      });
      return true;
    }
    const markUnreadMatch = /^\/api\/sessions\/([^/]+)\/mark-unread$/.exec(p);
    if (markUnreadMatch && req.method === 'POST') {
      const id = decodeURIComponent(markUnreadMatch[1]);
      markUnreadCalls.push(id);
      unreadBySession[id] = 1;
      markedUnread.add(id);
      const row = byId.get(id);
      if (row) row.unread = 1;
      sendJson(res, 200, {
        updated: 1,
        unread_by_session: { ...unreadBySession },
        category_by_session: categoryMap(),
        marked_unread: [...markedUnread],
      });
      return true;
    }
    const markReadMatch = /^\/api\/sessions\/([^/]+)\/mark-read$/.exec(p);
    if (markReadMatch && req.method === 'POST') {
      const id = decodeURIComponent(markReadMatch[1]);
      markReadCalls.push(id);
      delete unreadBySession[id];
      markedUnread.delete(id);
      const row = byId.get(id);
      if (row) row.unread = 0;
      sendJson(res, 200, {
        updated: 1,
        unread_by_session: { ...unreadBySession },
        category_by_session: categoryMap(),
        marked_unread: [...markedUnread],
      });
      return true;
    }
    const previewMatch = /^\/api\/sessions\/([^/]+)\/archive-preview$/.exec(p);
    if (previewMatch) {
      sendJson(res, 200, { tasks: 0, watches: 0, runs: 0, queued: 0, show_page_online: false });
      return true;
    }
    const restoreMatch = /^\/api\/sessions\/([^/]+)\/restore$/.exec(p);
    if (restoreMatch && req.method === 'POST') {
      const id = decodeURIComponent(restoreMatch[1]);
      restoreCalls.push(id);
      archived.delete(id);
      const row = byId.get(id);
      if (row) {
        emitSse(
          `event: session.activity\ndata: ${JSON.stringify({
            type: 'session.activity',
            data: {
              session_id: id,
              scope_id: row.scope_id,
              project_id: row.project_id,
              event: 'restored',
            },
          })}\n\n`,
        );
        sendJson(res, 200, { session: { ...row, status: 'active' } });
      } else {
        sendJson(res, 404, { error: 'not found' });
      }
      return true;
    }
    const bootMatch = /^\/api\/sessions\/([^/]+)\/bootstrap$/.exec(p);
    if (bootMatch) {
      const id = decodeURIComponent(bootMatch[1]);
      const row = byId.get(id);
      const sessObj = {
        id,
        scope_id: row?.scope_id || `avibe::topic::${id}`,
        project_id: row?.project_id ?? null,
        title: row?.title || id,
        agent_id: row?.agent_id ?? null,
        agent_name: row?.agent_name ?? null,
        agent_backend: row?.agent_backend ?? 'vibey',
        agent_variant: null,
        model: null,
        reasoning_effort: null,
        status: 'active',
        visibility: row?.visibility || 'topic',
        partner: row?.partner ?? 'main',
        pinned: false,
        agent_status: 'idle',
        workdir: '/fixture/work',
        native_session_id: null,
        created_at: now,
        updated_at: now,
        last_active_at: now,
        metadata: {},
      };
      sendJson(res, 200, {
        session: sessObj,
        capabilities: { can_chat: true },
        agents: [],
        default_agent_name: null,
        config: { ui: {} },
        messages: [{
          id: `msg_${id}_1`,
          session_id: id,
          scope_id: null,
          platform: 'avibe',
          type: 'result',
          author: 'agent',
          source: 'agent',
          text: `Topic message for ${sessObj.title}`,
          created_at: now,
          updated_at: now,
          delivered_at: now,
          read_at: now,
          content: {},
          metadata: { author_backend: 'vibey' },
        }],
        queued: [],
        next_after_id: null,
        next_before_id: null,
        draft: { text: '', updated_at: null },
        turn_state: {
          in_flight: null,
          foreground: 'idle',
          native_turn_started: false,
          pending_input_count: 0,
          background_activities: [],
          pending_activity_output_count: 0,
          connection: 'connected',
        },
      });
      return true;
    }
    if (/^\/api\/sessions\/[^/]+\/turn-state$/.test(p)) {
      sendJson(res, 200, { in_flight: null, foreground: 'idle', native_turn_started: false, pending_input_count: 0, background_activities: [], pending_activity_output_count: 0, connection: 'connected' });
      return true;
    }
    if (/^\/api\/sessions\/[^/]+\/queue$/.test(p)) { sendJson(res, 200, { queued: [] }); return true; }
    if (/^\/api\/sessions\/[^/]+\/browser-handovers$/.test(p)) { sendJson(res, 200, { handovers: [] }); return true; }
    if (/^\/api\/sessions\/[^/]+\/draft$/.test(p)) { sendJson(res, 200, { text: '', updated_at: null }); return true; }
    const msgsMatch = /^\/api\/sessions\/([^/]+)\/messages$/.exec(p);
    if (msgsMatch && req.method === 'GET') {
      const id = decodeURIComponent(msgsMatch[1]);
      sendJson(res, 200, { messages: [{ id: `msg_${id}_1`, session_id: id, type: 'result', author: 'agent', source: 'agent', text: `Topic message for ${id}`, created_at: now, updated_at: now, delivered_at: now, read_at: now, content: {}, metadata: { author_backend: 'vibey' } }], next_after_id: null, next_before_id: null });
      return true;
    }
    const sessMatch = /^\/api\/sessions\/([^/]+)$/.exec(p);
    if (sessMatch && req.method === 'GET') {
      const id = decodeURIComponent(sessMatch[1]);
      const row = byId.get(id);
      sendJson(res, 200, row ? { ...row, status: 'active' } : { id, title: id, status: 'active', visibility: 'topic', partner: 'main', agent_status: 'idle', capabilities: { can_chat: true, can_move: true, can_edit: true } });
      return true;
    }
    if (sessMatch && req.method === 'DELETE') {
      const id = decodeURIComponent(sessMatch[1]);
      archiveCalls.push(id);
      archived.add(id);
      const row = byId.get(id);
      sendJson(res, 200, row ? { ...row, status: 'archived' } : { id, status: 'archived' });
      return true;
    }
    if (p === '/api/sessions') {
      sendJson(res, 200, { sessions: [] });
      return true;
    }
    sendJson(res, 200, {});
    return true;
  }

  return { reset, stats, handle };
}

// ---------------------------------------------------------------------------
// Stateful mock backend for `mockMode: "inbox-mark-unread"` (PR #6689 /inbox)
// ---------------------------------------------------------------------------
function createInboxMarkUnreadMock(lang = 'zh') {
  const nowIso = new Date().toISOString();
  let sessions = [];
  let unreadBySession = {};
  let markedUnread = new Set();
  let markUnreadCalls = [];
  let markReadCalls = [];
  let todosList = [];
  let struckList = [];
  let todoPutCalls = [];

  function reset() {
    sessions = [];
    unreadBySession = {};
    markedUnread = new Set();
    markUnreadCalls = [];
    markReadCalls = [];

    // 10 READ rows at top of 全部, followed by 20 UNREAD rows below (30 total -> plenty of scroll room).
    for (let i = 1; i <= 10; i += 1) {
      const at = new Date(Date.now() - i * 60_000).toISOString();
      sessions.push({
        session_id: `ses-read-${i}`,
        scope_id: `avibe::project::proj-1`,
        project_id: 'proj-1',
        project_name: 'Regression',
        title: `Read conversation ${i}`,
        last_activity_at: at,
        last_message_author: 'agent',
        partner: null,
        agent_backend: 'vibey',
        summary: { text: `Read summary ${i}` },
        preview_message_id: `msg_read_${i}`,
        preview_text: `Read summary ${i}.`,
        preview_at: at,
        unread_count: 0,
        unread: false,
        category: 'session',
      });
    }
    for (let i = 1; i <= 20; i += 1) {
      const at = new Date(Date.now() - (10 + i) * 60_000).toISOString();
      const id = `ses-unread-${i}`;
      sessions.push({
        session_id: id,
        scope_id: `avibe::project::proj-1`,
        project_id: 'proj-1',
        project_name: 'Regression',
        title: `Unread conversation ${i}`,
        last_activity_at: at,
        last_message_author: 'agent',
        partner: null,
        agent_backend: 'vibey',
        summary: { text: `Unread summary ${i}` },
        preview_message_id: `msg_unread_${i}`,
        preview_text: `Unread summary ${i}.`,
        preview_at: at,
        unread_count: 1,
        unread: true,
        category: 'session',
      });
      unreadBySession[id] = 1;
    }
    const ago = (m) => new Date(Date.now() - m * 60_000).toISOString();
    todoPutCalls = [];
    todosList = [
      {
        id: 't_wait_1:0',
        message_id: 'm_wait_1',
        n: 0,
        session_id: 'ses-todo-1',
        partner: 'main',
        topic: '发布清单确认',
        kind: 'message',
        line: '确认发布清单',
        words: null,
        hurry: null,
        by: { kind: 'partner' },
        at: ago(12),
        answered_at: null,
        answered_by: null,
      },
      ...[1, 2, 3].map((k) => ({
        id: `t_swipe_${k}:0`,
        message_id: `m_swipe_${k}`,
        n: 0,
        session_id: `ses-todo-swipe-${k}`,
        partner: 'main',
        topic: `滑动划掉测试 ${k}`,
        kind: 'message',
        line: `待办滑动测试条目 ${k}`,
        words: null,
        hurry: null,
        by: { kind: 'partner' },
        at: ago(14 + k),
        answered_at: null,
        answered_by: null,
      })),
      ...Array.from({ length: 8 }, (_, idx) => ({
        id: `t_fill_${idx + 1}:0`,
        message_id: `m_fill_${idx + 1}`,
        n: 0,
        session_id: `ses-todo-fill-${idx + 1}`,
        partner: 'main',
        topic: `补充待办 ${idx + 1}`,
        kind: 'message',
        line: `补充待办条目 ${idx + 1} 保持列表可滚动`,
        words: null,
        hurry: null,
        by: { kind: 'partner' },
        at: ago(20 + idx),
        answered_at: null,
        answered_by: null,
      })),
      {
        id: 't_ans_1:0',
        message_id: 'm_ans_1',
        n: 0,
        session_id: 'ses-todo-2',
        partner: 'main',
        topic: '设计评审纪要',
        kind: 'message',
        line: '已回复的待办条目测试长按行为',
        words: null,
        hurry: null,
        by: { kind: 'partner' },
        at: ago(45),
        answered_at: ago(5),
        answered_by: { kind: 'me' },
      },
    ];
    struckList = [
      {
        id: 't_struck_1:0',
        message_id: 'm_struck_1',
        n: 0,
        session_id: 'ses-todo-3',
        partner: 'main',
        topic: '昨日回归检查',
        kind: 'message',
        line: '今天划掉的待办条目展开后长按测试',
        words: null,
        hurry: null,
        by: { kind: 'me' },
        at: ago(90),
        answered_at: null,
        answered_by: null,
        struck_by: { kind: 'me' },
        struck_at: ago(15),
        why: null,
      },
    ];
  }
  reset();

  function categoryMap() {
    const out = {};
    for (const id of Object.keys(unreadBySession)) out[id] = 'session';
    return out;
  }

  function stats() {
    return {
      markUnreadCalls: [...markUnreadCalls],
      markReadCalls: [...markReadCalls],
      markedUnreadIds: [...markedUnread],
      todoPutCalls: [...todoPutCalls],
    };
  }

  function handle(req, res, urlObj) {
    const p = urlObj.pathname;
    if (p === '/status') {
      sendJson(res, 200, { state: 'running' });
      return true;
    }
    if (!p.startsWith('/api/')) return false;

    if (p === '/api/session') {
      sendJson(res, 200, {
        remote: false,
        authenticated: true,
        authorization_state: 'current',
        instance_kind: 'personal',
        instance_role: 'owner',
        topic_list: true,
      });
      return true;
    }
    if (p === '/api/config') {
      sendJson(res, 200, {
        version: 'v2',
        setup_completed: false,
        capabilities: { model_hub: { enabled: true } },
        model_hub: { enabled: true },
        mode: 'local',
        setup_state: { needs_setup: false },
        platforms: { primary: 'slack', enabled: [] },
        runtime: {},
        agents: {
          codex: { enabled: true, cli_path: 'codex' },
          claude: { enabled: true, cli_path: 'claude' },
          opencode: { enabled: true, cli_path: 'opencode' },
        },
        agent: { default_cwd: '/fixture/work' },
        language: lang,
      });
      return true;
    }
    if (p === '/api/csrf-token') {
      sendJson(res, 200, { csrf_token: 'fixture' });
      return true;
    }
    if (p === '/api/bots') {
      sendJson(res, 200, {
        ok: true,
        bots: [{
          handle: 'main',
          display_name: '',
          avatar: { kind: 'mascot' },
          role: "The user's main Bot and first point of contact.",
          agent_name: 'main',
          session_id: 'ses_main',
          builtin: true,
        }],
      });
      return true;
    }
    if (p === '/api/agents' || p.startsWith('/api/agents/')) {
      sendJson(res, 200, {
        ok: true,
        agents: [{ name: 'vibey', backend: 'vibey', enabled: true }],
        default_agent_name: 'vibey',
      });
      return true;
    }
    if (p === '/api/projects' || p.startsWith('/api/workbench/projects-bootstrap')) {
      sendJson(res, 200, {
        projects: [{
          id: 'proj-1',
          scope_id: 'avibe::project::proj-1',
          display_name: 'Regression',
          folder_path: '/fixture/work/regression',
          created_at: '2026-01-01T00:00:00Z',
          last_active_at: nowIso,
          archived: false,
          capabilities: { can_chat: true, has_folder: true },
        }],
        sessions: {},
      });
      return true;
    }
    if (p === '/api/notifications/preferences') {
      sendJson(res, 200, { ok: true, preferences: { enabled: true, bots: true, sessions: true } });
      return true;
    }
    if (p === '/api/home/preferences') {
      sendJson(res, 200, { ok: true, preferences: { setup_later_on: null, setup_not_needed: [], tip_hidden_on: null, tips_enabled: true } });
      return true;
    }
    if (p === '/api/remote-access/status') {
      sendJson(res, 200, { ok: true, enabled: true, paired: true, running: true });
      return true;
    }
    if (p === '/api/web-push/status') {
      sendJson(res, 200, { ok: true, configured: false, public_key: '', subscription_count: 0 });
      return true;
    }
    if (p.startsWith('/api/vault/requests')) {
      sendJson(res, 200, { ok: true, requests: [] });
      return true;
    }
    if (p.startsWith('/api/devices/requests/pending')) {
      sendJson(res, 200, { requests: [] });
      return true;
    }
    if (p.startsWith('/api/version')) {
      sendJson(res, 200, { current: '3.2.15', latest: '3.2.15', has_update: false, build: { kind: 'package' } });
      return true;
    }
    if (p === '/api/events') {
      res.writeHead(200, {
        'content-type': 'text/event-stream; charset=utf-8',
        'cache-control': 'no-cache',
        connection: 'keep-alive',
      });
      res.write('retry: 150\n\n: idle\n\n');
      const ping = setInterval(() => {
        try { res.write(': ping\n\n'); } catch { clearInterval(ping); }
      }, 10000);
      req.on('close', () => clearInterval(ping));
      return true;
    }
    if (p === '/api/todos') {
      sendJson(res, 200, {
        todos: todosList,
        struck_today: struckList,
        server_time: new Date().toISOString(),
      });
      return true;
    }
    const todoPutMatch = /^\/api\/sessions\/([^/]+)\/messages\/([^/]+)\/todo$/.exec(p);
    if (todoPutMatch && req.method === 'PUT') {
      const sid = decodeURIComponent(todoPutMatch[1]);
      const mid = decodeURIComponent(todoPutMatch[2]);
      readBody(req).then((raw) => {
        const body = JSON.parse(raw || '{}');
        todoPutCalls.push({ sid, mid, waits: body.waits, hurry: body.hurry });
        const hit = todosList.find((t) => t.message_id === mid);
        if (body.waits === false && hit) {
          todosList = todosList.filter((t) => t.id !== hit.id);
          const struck = { ...hit, struck_by: { kind: 'me' }, struck_at: new Date().toISOString(), why: null };
          struckList = [struck, ...struckList];
          sendJson(res, 200, { todo: struck, changed: true });
          return;
        }
        if ('hurry' in body && hit) {
          hit.hurry = body.hurry ?? null;
          sendJson(res, 200, { todo: hit, changed: true });
          return;
        }
        sendJson(res, 200, { todo: hit || null, changed: false });
      });
      return true;
    }
    if (p === '/api/keeps') {
      sendJson(res, 200, { keeps: [] });
      return true;
    }
    if (p === '/api/inbox') {
      const unreadOnly = urlObj.searchParams.get('unread_only') === '1';
      const rows = sessions
        .map((s) => {
          const count = unreadBySession[s.session_id] ?? 0;
          return { ...s, unread_count: count, unread: count > 0 };
        })
        .filter((s) => (!unreadOnly || s.unread_count > 0));
      const total = Object.values(unreadBySession).reduce((a, b) => a + b, 0);
      sendJson(res, 200, {
        sessions: rows,
        next_cursor: null,
        unread_by_session: { ...unreadBySession },
        category_by_session: categoryMap(),
        marked_unread: [...markedUnread],
        seen_by_session: {},
        unread_total: total,
        unread_sessions: Object.keys(unreadBySession).length,
      });
      return true;
    }
    const markUnreadMatch = /^\/api\/sessions\/([^/]+)\/mark-unread$/.exec(p);
    if (markUnreadMatch && req.method === 'POST') {
      const id = decodeURIComponent(markUnreadMatch[1]);
      markUnreadCalls.push(id);
      unreadBySession[id] = 1;
      markedUnread.add(id);
      sendJson(res, 200, {
        updated: 1,
        unread_by_session: { ...unreadBySession },
        category_by_session: categoryMap(),
        marked_unread: [...markedUnread],
      });
      return true;
    }
    const markReadMatch = /^\/api\/sessions\/([^/]+)\/mark-read$/.exec(p);
    if (markReadMatch && req.method === 'POST') {
      const id = decodeURIComponent(markReadMatch[1]);
      markReadCalls.push(id);
      delete unreadBySession[id];
      markedUnread.delete(id);
      sendJson(res, 200, {
        updated: 1,
        unread_by_session: { ...unreadBySession },
        category_by_session: categoryMap(),
        marked_unread: [...markedUnread],
      });
      return true;
    }
    const bootMatch = /^\/api\/sessions\/([^/]+)\/bootstrap$/.exec(p);
    if (bootMatch) {
      const id = decodeURIComponent(bootMatch[1]);
      const found = sessions.find((s) => s.session_id === id);
      const todoRow = todosList.find((t) => t.session_id === id) || struckList.find((t) => t.session_id === id);
      const title = found ? found.title : (todoRow ? todoRow.topic : id);
      const sessObj = {
        id,
        scope_id: todoRow ? `avibe::topic::${id}` : 'avibe::project::proj-1',
        project_id: todoRow ? null : 'proj-1',
        title,
        agent_id: null,
        agent_name: null,
        agent_backend: 'vibey',
        agent_variant: null,
        model: null,
        reasoning_effort: null,
        status: 'active',
        visibility: todoRow ? 'topic' : 'foreground',
        partner: todoRow ? 'main' : null,
        pinned: false,
        agent_status: 'idle',
        workdir: '/fixture/work',
        native_session_id: null,
        created_at: nowIso,
        updated_at: nowIso,
        last_active_at: nowIso,
        metadata: {},
      };
      sendJson(res, 200, {
        session: sessObj,
        capabilities: { can_chat: true },
        agents: [],
        default_agent_name: null,
        config: { ui: {} },
        messages: [{
          id: todoRow ? todoRow.message_id : `msg_${id}_1`,
          session_id: id,
          scope_id: null,
          platform: 'avibe',
          type: 'result',
          author: 'agent',
          source: 'agent',
          text: todoRow ? todoRow.line : `Hello from ${title}`,
          created_at: nowIso,
          updated_at: nowIso,
          delivered_at: nowIso,
          read_at: nowIso,
          content: {},
          metadata: { author_backend: 'vibey' },
        }],
        queued: [],
        next_after_id: null,
        next_before_id: null,
        draft: { text: '', updated_at: null },
        turn_state: {
          in_flight: null,
          foreground: 'idle',
          native_turn_started: false,
          pending_input_count: 0,
          background_activities: [],
          pending_activity_output_count: 0,
          connection: 'connected',
        },
      });
      return true;
    }
    if (/^\/api\/sessions\/[^/]+\/turn-state$/.test(p)) {
      sendJson(res, 200, { in_flight: null, foreground: 'idle', native_turn_started: false, pending_input_count: 0, background_activities: [], pending_activity_output_count: 0, connection: 'connected' });
      return true;
    }
    if (/^\/api\/sessions\/[^/]+\/queue$/.test(p)) { sendJson(res, 200, { queued: [] }); return true; }
    if (/^\/api\/sessions\/[^/]+\/browser-handovers$/.test(p)) { sendJson(res, 200, { handovers: [] }); return true; }
    if (/^\/api\/sessions\/[^/]+\/draft$/.test(p)) { sendJson(res, 200, { text: '', updated_at: null }); return true; }
    const msgsMatch = /^\/api\/sessions\/([^/]+)\/messages$/.exec(p);
    if (msgsMatch) {
      const id = decodeURIComponent(msgsMatch[1]);
      sendJson(res, 200, {
        messages: [{
          id: `msg_${id}_1`,
          session_id: id,
          type: 'result',
          author: 'agent',
          source: 'agent',
          text: `Hello from ${id}`,
          created_at: nowIso,
          updated_at: nowIso,
          delivered_at: nowIso,
          read_at: nowIso,
          content: {},
          metadata: { author_backend: 'vibey' },
        }],
        next_after_id: null,
        next_before_id: null,
      });
      return true;
    }
    const sessMatch = /^\/api\/sessions\/([^/]+)$/.exec(p);
    if (sessMatch && req.method === 'GET') {
      const id = decodeURIComponent(sessMatch[1]);
      const found = sessions.find((s) => s.session_id === id);
      sendJson(res, 200, {
        id,
        session_id: id,
        scope_id: 'avibe::project::proj-1',
        project_id: 'proj-1',
        title: found ? found.title : id,
        status: 'active',
        agent_backend: 'vibey',
        agent_status: 'idle',
        capabilities: { can_chat: true, can_move: true, can_edit: true },
      });
      return true;
    }
    sendJson(res, 200, {});
    return true;
  }

  return { reset, stats, handle };
}

// ---------------------------------------------------------------------------
// Stateful mock backend for `mockMode: "chat-todo"` (PR #6829 /chat/top_walk_1)
// ---------------------------------------------------------------------------
function createChatTodoMock(lang = 'zh', bilingual = false) {
  const now = Date.now();
  const iso = (offsetSec) => new Date(now + offsetSec * 1000).toISOString();
  const roomId = 'top_walk_1';

  const topicSession = {
    id: roomId,
    scope_id: `avibe::topic::${roomId}`,
    project_id: null,
    title: 'Release checklist',
    agent_id: null,
    agent_name: null,
    agent_backend: null,
    agent_variant: null,
    model: null,
    reasoning_effort: null,
    status: 'active',
    visibility: 'topic',
    partner: 'main',
    pinned: false,
    agent_status: 'idle',
    workdir: null,
    native_session_id: null,
    created_at: iso(-900),
    updated_at: iso(-120),
    last_active_at: iso(-120),
    metadata: {},
  };

  const messages = bilingual
    ? [
        {
          id: 'm_zh',
          session_id: roomId,
          scope_id: null,
          platform: 'avibe',
          type: 'result',
          author: 'agent',
          source: 'agent',
          text: [
            '第一段中文测试用来验证长按选中文字之后，在手指拖动与停顿期间工具栏是否始终保持隐藏。',
            '第二段继续提供足够的行高与字数，方便缓慢拖动蓝色结束手柄跨越两三行并记录每次选区变化间隔。',
            '第三段记录不同拖动速度下连续选区事件之间的最长静默时间，确认松手之前不会中途弹出工具栏。',
            '第四段留在气泡底部附近，确保手指停顿一秒后松开时能够准确测量工具栏出现的毫秒延迟。',
          ].join('\n\n'),
          created_at: iso(-400),
          updated_at: iso(-400),
          delivered_at: iso(-400),
          read_at: iso(-400),
          content: {},
          metadata: { author_backend: 'vibey' },
        },
        {
          id: 'm_en',
          session_id: roomId,
          scope_id: null,
          platform: 'avibe',
          type: 'result',
          author: 'agent',
          source: 'agent',
          text: [
            'First English paragraph verifies that dragging after a long press keeps the selection toolbar hidden until lift.',
            'Second paragraph supplies multiple wrapped lines so slow end handle drags cross several words smoothly.',
            'Third paragraph measures the longest silence between consecutive selectionchange callbacks at each speed.',
            'Fourth paragraph anchors the bottom edge of the bubble with comfortable vertical room above the composer.',
          ].join('\n\n'),
          created_at: iso(-180),
          updated_at: iso(-180),
          delivered_at: iso(-180),
          read_at: iso(-180),
          content: {},
          metadata: { author_backend: 'vibey' },
        },
      ]
    : [
    {
      id: 'm_top',
      session_id: roomId,
      scope_id: null,
      platform: 'avibe',
      type: 'result',
      author: 'agent',
      source: 'agent',
      text: [
        'Alpha release checklist verifies simulator artifacts cleanly.',
        'Bravo telemetry confirms native touch events arrive first.',
        'Charlie deployment notes cover tunnel rotation and runtime.',
        'Delta security review inspects vault custody isolation.',
      ].join('\n\n'),
      created_at: iso(-600),
      updated_at: iso(-600),
      delivered_at: iso(-600),
      read_at: iso(-600),
      content: {},
      metadata: { author_backend: 'vibey' },
    },
    {
      id: 'm_mid',
      session_id: roomId,
      scope_id: null,
      platform: 'avibe',
      type: 'result',
      author: 'agent',
      source: 'agent',
      text: [
        'Hotel partner summary highlights every urgent follow-up.',
        'India selection toolbar marks chosen passages cleanly.',
        'Juliet saved quotes persist privately across sessions.',
        'Kilo hosted simulators check WebKit gesture behavior.',
        'Lima gesture lock balances tap drift against swipes.',
      ].join('\n\n'),
      created_at: iso(-300),
      updated_at: iso(-300),
      delivered_at: iso(-300),
      read_at: iso(-300),
      content: {},
      metadata: { author_backend: 'vibey' },
    },
    {
      id: 'm_bot',
      session_id: roomId,
      scope_id: null,
      platform: 'avibe',
      type: 'result',
      author: 'agent',
      source: 'agent',
      text: [
        'Oscar closing paragraph anchors the lower viewport neatly.',
        'Papa verification confirms normal bubble taps open actions.',
      ].join('\n\n'),
      created_at: iso(-120),
      updated_at: iso(-120),
      delivered_at: iso(-120),
      read_at: iso(-120),
      content: {},
      metadata: { author_backend: 'vibey' },
    },
  ];

  let nextN = 1;
  let todos = [];
  let struckToday = [];
  let keeps = [];
  let todoPutCalls = [];
  let keepPutCalls = [];

  function reset() {
    nextN = 1;
    todos = [];
    struckToday = [];
    keeps = [];
    todoPutCalls = [];
    keepPutCalls = [];
  }
  reset();

  function stats() {
    return {
      todoPutCalls: [...todoPutCalls],
      keepPutCalls: [...keepPutCalls],
      todosCount: todos.length,
      keepsCount: keeps.length,
    };
  }

  function handle(req, res, urlObj) {
    const p = urlObj.pathname;
    if (p === '/status') {
      sendJson(res, 200, { state: 'running' });
      return true;
    }
    if (!p.startsWith('/api/')) return false;

    if (p === '/api/session') {
      sendJson(res, 200, {
        remote: false,
        authenticated: true,
        authorization_state: 'current',
        instance_kind: 'personal',
        instance_role: 'owner',
        topic_list: true,
      });
      return true;
    }
    if (p === '/api/config') {
      sendJson(res, 200, {
        version: 'v2',
        setup_completed: false,
        capabilities: { model_hub: { enabled: true } },
        model_hub: { enabled: true },
        mode: 'local',
        setup_state: { needs_setup: false },
        platforms: { primary: 'slack', enabled: [] },
        runtime: {},
        agents: { vibey: { enabled: true, cli_path: 'vibey' } },
        agent: { default_cwd: '/fixture/work' },
        language: lang,
      });
      return true;
    }
    if (p === '/api/csrf-token') {
      sendJson(res, 200, { csrf_token: 'fixture' });
      return true;
    }
    if (p === '/api/bots') {
      sendJson(res, 200, {
        ok: true,
        bots: [{
          handle: 'main',
          display_name: '奶酪包',
          avatar: { kind: 'mascot' },
          role: "The user's main Bot.",
          agent_name: 'main',
          session_id: 'ses_main',
          builtin: true,
        }],
      });
      return true;
    }
    if (p === '/api/agents' || p.startsWith('/api/agents/')) {
      sendJson(res, 200, {
        ok: true,
        agents: [{ name: 'vibey', backend: 'vibey', enabled: true }],
        default_agent_name: 'vibey',
      });
      return true;
    }
    if (p === '/api/projects' || p.startsWith('/api/workbench/projects-bootstrap')) {
      sendJson(res, 200, { projects: [], sessions: {} });
      return true;
    }
    if (p === '/api/events') {
      res.writeHead(200, {
        'content-type': 'text/event-stream; charset=utf-8',
        'cache-control': 'no-cache',
        connection: 'keep-alive',
      });
      res.write('retry: 150\n\n: idle\n\n');
      const ping = setInterval(() => {
        try { res.write(': ping\n\n'); } catch { clearInterval(ping); }
      }, 10000);
      req.on('close', () => clearInterval(ping));
      return true;
    }
    if (p === '/api/inbox' || p.startsWith('/api/inbox/')) {
      sendJson(res, 200, {
        sessions: [{
          session_id: roomId,
          scope_id: topicSession.scope_id,
          project_id: null,
          project_name: null,
          title: topicSession.title,
          last_activity_at: iso(-120),
          last_message_author: 'agent',
          partner: 'main',
          agent_backend: 'vibey',
          preview_text: 'Oscar closing paragraph...',
          preview_at: iso(-120),
          unread_count: 0,
          unread: false,
          category: 'bot',
        }],
        next_cursor: null,
        unread_by_session: {},
        category_by_session: {},
        marked_unread: [],
        seen_by_session: {},
        unread_total: 0,
        unread_sessions: 0,
      });
      return true;
    }
    if (p === '/api/todos') {
      sendJson(res, 200, { todos, struck_today: struckToday, server_time: new Date().toISOString() });
      return true;
    }
    if (p === '/api/keeps') {
      sendJson(res, 200, { keeps });
      return true;
    }
    if (p === `/api/sessions/${roomId}`) {
      sendJson(res, 200, topicSession);
      return true;
    }
    if (p === `/api/sessions/${roomId}/bootstrap`) {
      sendJson(res, 200, {
        session: topicSession,
        capabilities: { can_chat: true },
        agents: [],
        default_agent_name: null,
        config: { ui: {} },
        messages,
        queued: [],
        next_after_id: null,
        next_before_id: null,
        draft: { text: '', updated_at: null },
        turn_state: {
          in_flight: null,
          foreground: 'idle',
          native_turn_started: false,
          pending_input_count: 0,
          background_activities: [],
          pending_activity_output_count: 0,
          connection: 'connected',
        },
      });
      return true;
    }
    if (p === `/api/sessions/${roomId}/turn-state`) {
      sendJson(res, 200, {
        in_flight: null,
        foreground: 'idle',
        native_turn_started: false,
        pending_input_count: 0,
        background_activities: [],
        pending_activity_output_count: 0,
        connection: 'connected',
      });
      return true;
    }
    if (p === `/api/sessions/${roomId}/queue`) {
      sendJson(res, 200, { queued: [] });
      return true;
    }
    if (p === `/api/sessions/${roomId}/browser-handovers`) {
      sendJson(res, 200, { handovers: [] });
      return true;
    }
    if (p === `/api/sessions/${roomId}/draft`) {
      sendJson(res, 200, { text: '', updated_at: null });
      return true;
    }
    if (p === `/api/sessions/${roomId}/messages` && req.method === 'GET') {
      sendJson(res, 200, { messages, next_after_id: null, next_before_id: null });
      return true;
    }
    const todoPut = new RegExp(`^/api/sessions/${roomId}/messages/([^/]+)/todo$`).exec(p);
    if (todoPut && req.method === 'PUT') {
      const mid = decodeURIComponent(todoPut[1]);
      readBody(req).then((raw) => {
        const body = JSON.parse(raw || '{}');
        todoPutCalls.push({ mid, words: body.words || null, waits: body.waits });
        const n = nextN++;
        const msg = messages.find((m) => m.id === mid);
        const item = {
          id: `${mid}:${n}`,
          message_id: mid,
          n,
          session_id: roomId,
          partner: 'main',
          topic: topicSession.title,
          kind: 'message',
          line: body.words ? body.words.text : String(msg?.text || ''),
          words: body.words ? { ...body.words, of: 1 } : null,
          hurry: null,
          by: { kind: 'me' },
          at: new Date().toISOString(),
          answered_at: null,
          answered_by: null,
        };
        todos.push(item);
        sendJson(res, 200, { todo: item, changed: true });
      });
      return true;
    }
    const keepPut = new RegExp(`^/api/sessions/${roomId}/messages/([^/]+)/keep$`).exec(p);
    if (keepPut && req.method === 'PUT') {
      const mid = decodeURIComponent(keepPut[1]);
      readBody(req).then((raw) => {
        const body = JSON.parse(raw || '{}');
        keepPutCalls.push({ mid, words: body.words || null, kept: Boolean(body.kept) });
        const id = body.words ? `${mid}#${body.words.nth}:${body.words.text}` : mid;
        const msg = messages.find((m) => m.id === mid);
        if (body.kept) {
          const item = {
            id,
            message_id: mid,
            session_id: roomId,
            partner: 'main',
            topic: topicSession.title,
            title: topicSession.title,
            line: body.words ? body.words.text : String(msg?.text || ''),
            words: body.words ? { ...body.words, of: 1 } : null,
            at: new Date().toISOString(),
          };
          if (!keeps.some((k) => k.id === id)) keeps.push(item);
          sendJson(res, 200, { kept: true, keep: item, changed: true });
        } else {
          keeps = keeps.filter((k) => k.id !== id);
          sendJson(res, 200, { kept: false, keep: null, changed: true });
        }
      });
      return true;
    }
    if (p === '/api/notifications/preferences') {
      sendJson(res, 200, { ok: true, preferences: { enabled: true, bots: true, sessions: true } });
      return true;
    }
    if (p === '/api/home/preferences') {
      sendJson(res, 200, { ok: true, preferences: { setup_later_on: null, setup_not_needed: [], tip_hidden_on: null, tips_enabled: true } });
      return true;
    }
    if (p === '/api/remote-access/status') {
      sendJson(res, 200, { ok: true, enabled: true, paired: true, running: true });
      return true;
    }
    if (p === '/api/web-push/status') {
      sendJson(res, 200, { ok: true, configured: false, public_key: '', subscription_count: 0 });
      return true;
    }
    if (p.startsWith('/api/vault/requests')) {
      sendJson(res, 200, { ok: true, requests: [] });
      return true;
    }
    if (p.startsWith('/api/devices/requests/pending')) {
      sendJson(res, 200, { requests: [] });
      return true;
    }
    if (p.startsWith('/api/version')) {
      sendJson(res, 200, { current: '3.2.15', latest: '3.2.15', has_update: false, build: { kind: 'package' } });
      return true;
    }
    sendJson(res, 200, {});
    return true;
  }

  return { reset, stats, handle };
}

const PROBE_CLIENT_JS = String.raw`
(function () {
  if (window.__AVIBE_FINGER_PROBE__) return;
  const search = new URLSearchParams(window.location.search);
  const token = search.get('__probe');
  if (!token) return;

  if (search.get('__clear') === '1') {
    try { window.localStorage.clear(); } catch {}
  }
  const lang = search.get('__lang');
  if (lang) {
    try { window.localStorage.setItem('i18nextLng', lang); } catch {}
  }

  // Optional forward-history seeding: navigate once to /__forward_page which calls history.back()
  // so that this page sits in the middle of [/__entry, *current*, /__forward_page].
  // Never call location.reload() on bfcache pageshow because reload wipes forward history.
  let probeStarted = false;
  function startProbeOnce() {
    if (probeStarted) return;
    probeStarted = true;
    installProbe();
  }

  if (search.get('__seedForward') === '1') {
    const seedKey = '__finger_seeded_fwd_' + token;
    if (sessionStorage.getItem(seedKey) !== '1') {
      sessionStorage.setItem(seedKey, '1');
      window.addEventListener('pageshow', function (ev) {
        if (ev.persisted) startProbeOnce();
      });
      setTimeout(function () {
        window.location.href = '/__forward_page?token=' + encodeURIComponent(token);
      }, 220);
      return;
    }
  }
  startProbeOnce();

  function installProbe() {

  const state = {
    token,
    events: [],
    firstFiveTouchMoves: [],
    touchStart: null,
    downT: null,
    downWall: null,
    downRowId: null,
    downSlider: null,
    downAction: null,
    activePointer: false,
    maxAbsTx: 0,
    lastTx: 0,
    lastArmed: null,
    computedAtDown: null,
    scrollStart: 0,
    scrollMaxDelta: 0,
    dragStarts: 0,
    contextMenus: 0,
    selectionChanges: [],
    selectionToolbarTimeline: [],
    selectionToolbarWasVisible: false,
    selectionToolbarCurrentElId: null,
    maxSelectionLen: 0,
    maxSelectionText: '',
    dialogOpenCount: 0,
    dialogWasVisible: false,
    clicks: [],
    navChanges: [],
    messageBarEverOpened: false,
    messageBarOpenedAt: null,
  };

  let nextToolbarElId = 1;
  const toolbarElIds = new WeakMap();
  function getToolbarElId(el) {
    if (!el) return null;
    let id = toolbarElIds.get(el);
    if (!id) {
      id = nextToolbarElId++;
      toolbarElIds.set(el, id);
    }
    return id;
  }

  // Isolate clipboard on simulator runs (native + fallback paths).
  try {
    Object.defineProperty(navigator, 'clipboard', {
      configurable: true,
      value: { writeText: async () => undefined, readText: async () => '' },
    });
  } catch (e) {}
  try {
    document.execCommand = () => true;
  } catch (e) {}

  function getVisibleSelToolbar() {
    const tb = [...document.querySelectorAll('[role="toolbar"]')].find((el) => !el.hasAttribute('data-message-bar'));
    if (!tb) return null;
    const r = tb.getBoundingClientRect();
    if (r.width <= 0 || r.height <= 0) return null;
    const cs = window.getComputedStyle(tb);
    if (cs.display === 'none' || cs.visibility === 'hidden' || parseFloat(cs.opacity || '1') <= 0.01) return null;
    return tb;
  }

  function isSelToolbarVisibleNow() {
    return Boolean(getVisibleSelToolbar());
  }

  function recordSelToolbarEdge(reason) {
    const tb = getVisibleSelToolbar();
    const vis = Boolean(tb);
    const elId = getToolbarElId(tb);
    if (vis !== state.selectionToolbarWasVisible || (vis && elId !== state.selectionToolbarCurrentElId)) {
      state.selectionToolbarWasVisible = vis;
      state.selectionToolbarCurrentElId = elId;
      const s = window.getSelection ? window.getSelection() : null;
      const txt = s ? s.toString() : '';
      const ev = {
        type: vis ? 'toolbar_appear' : 'toolbar_disappear',
        reason,
        elId,
        perf: Math.round(performance.now() * 100) / 100,
        wall: Date.now(),
        selLen: txt.length,
        selText: txt.slice(0, 60),
      };
      state.selectionToolbarTimeline.push(ev);
      if (state.events.length < 400) state.events.push(ev);
    }
  }

  function hasVisibleDialogNow() {
    return [...document.querySelectorAll('[role="dialog"]')].some((d) => {
      const r = d.getBoundingClientRect();
      return r.width > 0 && r.height > 0;
    });
  }

  let msgBarObserverInstalled = false;
  function ensureMessageBarObserver() {
    if (msgBarObserverInstalled || !document.body) return;
    msgBarObserverInstalled = true;
    const obs = new MutationObserver(() => {
      if (document.querySelector('[data-message-bar]')) {
        if (!state.messageBarEverOpened) {
          state.messageBarEverOpened = true;
          state.messageBarOpenedAt = Date.now();
        }
      }
      const dlgVis = hasVisibleDialogNow();
      if (dlgVis && !state.dialogWasVisible) {
        state.dialogOpenCount += 1;
      }
      state.dialogWasVisible = dlgVis;
      recordSelToolbarEdge('mutation');
    });
    obs.observe(document.body, {
      childList: true,
      subtree: true,
      attributes: true,
      attributeFilter: ['style', 'class', 'hidden', 'data-state'],
    });
  }

  function getScrollEl() {
    const cat = document.querySelector('.model-hub-catalog-scroll');
    if (cat) return cat;
    const shell = document.getElementById('app-shell-scroll');
    if (shell && shell.scrollHeight > shell.clientHeight + 10) return shell;
    const side = document.querySelector('aside .overflow-y-auto');
    if (side && side.scrollHeight > side.clientHeight + 10) return side;
    return shell || side || document.scrollingElement || document.documentElement;
  }

  function getScrollTop() {
    const el = getScrollEl();
    return el ? Math.round(el.scrollTop) : Math.round(window.scrollY || 0);
  }

  function parseTx(el) {
    if (!el) return 0;
    const t = getComputedStyle(el).transform;
    if (!t || t === 'none') return 0;
    const m = /matrix\(([^)]+)\)/.exec(t);
    if (m) {
      const tx = Number(m[1].split(',')[4]);
      return Number.isFinite(tx) ? Math.round(tx * 10) / 10 : 0;
    }
    const m3 = /matrix3d\(([^)]+)\)/.exec(t);
    if (m3) {
      const tx = Number(m3[1].split(',')[12]);
      return Number.isFinite(tx) ? Math.round(tx * 10) / 10 : 0;
    }
    return 0;
  }

  function parseTranslateY(el) {
    if (!el) return 0;
    const cs = getComputedStyle(el);
    const tr = cs.translate;
    if (tr && tr !== 'none') {
      const parts = tr.trim().split(/\s+/);
      const yStr = parts.length >= 2 ? parts[1] : parts[0];
      const v = parseFloat(yStr);
      if (Number.isFinite(v)) return Math.round(v * 10) / 10;
    }
    const t = cs.transform;
    if (!t || t === 'none') return 0;
    const m = /matrix\(([^)]+)\)/.exec(t);
    if (m) {
      const ty = Number(m[1].split(',')[5]);
      return Number.isFinite(ty) ? Math.round(ty * 10) / 10 : 0;
    }
    return 0;
  }

  function descEl(el) {
    if (!el || !(el instanceof Element)) return String(el);
    const tag = el.tagName.toLowerCase();
    const id = el.id ? '#' + el.id : '';
    const ds = el.getAttribute('data-inbox-session-id')
      ? '[session=' + el.getAttribute('data-inbox-session-id') + ']'
      : (el.getAttribute('data-topic')
        ? '[topic=' + el.getAttribute('data-topic') + ']'
        : (el.getAttribute('data-flip-id') ? '[flip=' + el.getAttribute('data-flip-id') + ']' : ''));
    const cls = typeof el.className === 'string'
      ? '.' + el.className.trim().split(/\s+/).slice(0, 4).join('.')
      : '';
    return tag + id + ds + cls;
  }

  function styleSnapshot(el) {
    if (!el || !(el instanceof Element)) return null;
    const cs = getComputedStyle(el);
    return {
      el: descEl(el),
      className: typeof el.className === 'string' ? el.className : '',
      touchAction: cs.touchAction,
      webkitTouchCallout: cs.getPropertyValue('-webkit-touch-callout'),
      webkitUserSelect: cs.getPropertyValue('-webkit-user-select'),
      userSelect: cs.userSelect,
      webkitUserDrag: cs.getPropertyValue('-webkit-user-drag'),
      overflowX: cs.overflowX,
      overflowY: cs.overflowY,
      transform: cs.transform,
      scale: cs.scale,
      pointerEvents: cs.pointerEvents,
    };
  }

  function findRowFromTarget(target) {
    if (!target || !(target instanceof Element)) return null;
    return (
      target.closest('[data-inbox-session-id]')
      || target.closest('a[data-topic]')
      || target.closest('[data-topic]')
      || target.closest('.model-hub-catalog-row')
      || target.closest('.model-hub-route-hop')
      || target.closest('article')
    );
  }

  function findSliderAndAction(row) {
    if (!row) return { flip: null, slider: null, action: null };
    const flip = row.closest('[data-flip-id]') || row.parentElement?.parentElement || null;
    const slider = (flip && flip.querySelector('[data-swipe-slider]')) || row.parentElement || null;
    const action = flip
      ? (flip.querySelector('.swipe-action') || flip.querySelector('[data-swipe-side]')?.parentElement || null)
      : null;
    return { flip, slider, action };
  }

  function readArmed(action) {
    if (!action) return null;
    const v = action.style?.getPropertyValue('--swipe-armed') || getComputedStyle(action).getPropertyValue('--swipe-armed');
    return v ? v.trim() : null;
  }

  function updateLogElement() {
    const el = document.getElementById('__finger_probe_log');
    if (!el) return;
    el.textContent = JSON.stringify({
      count: state.events.length,
      maxAbsTx: state.maxAbsTx,
      lastTx: state.lastTx,
      armed: state.lastArmed,
      events: state.events.slice(-40),
    });
  }

  let liveTimer = null;
  let lastLivePush = 0;
  function pushLive(reason, force) {
    const now = Date.now();
    if (!force && now - lastLivePush < 70) return;
    lastLivePush = now;
    const tx = parseTx(state.downSlider);
    if (Math.abs(tx) > Math.abs(state.maxAbsTx)) state.maxAbsTx = tx;
    state.lastTx = tx;
    state.lastArmed = readArmed(state.downAction);
    const sheet = document.querySelector('[role="dialog"]');
    const payload = {
      wall: now,
      reason,
      activePointer: state.activePointer,
      rowId: state.downRowId,
      tx,
      maxAbsTx: state.maxAbsTx,
      armed: state.lastArmed,
      scrollTop: getScrollTop(),
      hash: window.location.hash,
      pathname: window.location.pathname,
      windowDragging: document.documentElement.hasAttribute('data-dragging'),
      dragOverlayCount: document.querySelectorAll('.model-hub-drag-overlay, [data-project-drag-preview]').length,
      sheetTranslateY: sheet ? parseTranslateY(sheet) : 0,
      dialogVisible: Boolean(sheet),
      eventCount: state.events.length,
      firstFiveTouchMoves: state.firstFiveTouchMoves,
      lastEvent: state.events[state.events.length - 1] || null,
    };
    fetch('/__probe/live?token=' + encodeURIComponent(token), {
      method: 'POST',
      headers: { 'content-type': 'application/json' },
      body: JSON.stringify(payload),
      keepalive: true,
    }).catch(() => {});
  }

  function record(evtObj) {
    if (state.events.length < 400) {
      state.events.push(evtObj);
    }
    updateLogElement();
  }

  function onPointer(e) {
    const wall = Date.now();
    if (e.type === 'pointerdown') {
      state.downT = e.timeStamp;
      state.downWall = wall;
      state.activePointer = true;
      state.scrollStart = getScrollTop();
      state.scrollMaxDelta = 0;
      const row = findRowFromTarget(e.target);
      const { flip, slider, action } = findSliderAndAction(row);
      state.downRowId = row?.getAttribute('data-inbox-session-id') || row?.getAttribute('data-topic') || null;
      state.downSlider = slider;
      state.downAction = action;
      state.computedAtDown = {
        target: styleSnapshot(e.target),
        link: styleSnapshot(e.target instanceof Element ? e.target.closest('a') : null),
        row: styleSnapshot(row),
        slider: styleSnapshot(slider),
        flip: styleSnapshot(flip),
        scrollParent: styleSnapshot(getScrollEl()),
      };
    }
    const tx = parseTx(state.downSlider);
    if (Math.abs(tx) > Math.abs(state.maxAbsTx)) state.maxAbsTx = tx;
    state.lastTx = tx;
    state.lastArmed = readArmed(state.downAction);

    const dt = state.downT != null ? Math.round(e.timeStamp - state.downT) : 0;
    const rec = {
      type: e.type,
      t: Math.round(e.timeStamp),
      dt,
      wall,
      pointerId: e.pointerId,
      pointerType: e.pointerType,
      isPrimary: e.isPrimary,
      x: Math.round(e.clientX * 10) / 10,
      y: Math.round(e.clientY * 10) / 10,
      target: descEl(e.target),
      insideLink: Boolean(e.target instanceof Element && e.target.closest('a')),
      rowId: state.downRowId,
      tx,
      armed: state.lastArmed,
      scrollTop: getScrollTop(),
    };
    record(rec);

    if (e.type === 'pointerdown' || e.type === 'pointercancel' || e.type === 'pointerup' || e.type === 'gotpointercapture' || e.type === 'lostpointercapture') {
      if (e.type === 'pointercancel' || e.type === 'pointerup') {
        state.activePointer = false;
        if (liveTimer) { clearTimeout(liveTimer); liveTimer = null; }
      }
      pushLive(e.type, true);
    } else if (e.type === 'pointermove') {
      pushLive('pointermove', false);
      if (liveTimer) clearTimeout(liveTimer);
      liveTimer = setTimeout(() => pushLive('hold-settle', true), 180);
    }
  }

  for (const name of ['pointerdown', 'pointermove', 'pointercancel', 'pointerup', 'gotpointercapture', 'lostpointercapture']) {
    window.addEventListener(name, onPointer, { capture: true, passive: true });
  }

  function onTouch(e) {
    const pt = e.touches?.[0] || e.changedTouches?.[0];
    if (e.type === 'touchstart' && pt) {
      state.touchStart = {
        x: pt.clientX,
        y: pt.clientY,
        t: e.timeStamp,
        scrollTop: getScrollTop(),
      };
    }
    const dt = state.downT != null ? Math.round(e.timeStamp - state.downT) : 0;
    if (e.type === 'touchmove') {
      const tmCount = state.events.filter((x) => x.type === 'touchmove').length;
      if (tmCount >= 5) return;
    }
    record({
      type: e.type,
      t: Math.round(e.timeStamp),
      dt,
      wall: Date.now(),
      x: pt ? Math.round(pt.clientX * 10) / 10 : null,
      y: pt ? Math.round(pt.clientY * 10) / 10 : null,
      perf: Math.round(performance.now() * 100) / 100,
      touchesLen: e.touches ? e.touches.length : 0,
      changedTouchesLen: e.changedTouches ? e.changedTouches.length : 0,
      cancelable: e.cancelable,
      defaultPrevented: e.defaultPrevented,
      target: descEl(e.target),
      tx: parseTx(state.downSlider),
    });
  }
  for (const name of ['touchstart', 'touchcancel', 'touchend']) {
    window.addEventListener(name, onTouch, { capture: true, passive: true });
  }
  // Bubble phase for touchmove so defaultPrevented reflects what the row's own listener did!
  window.addEventListener('touchmove', (e) => {
    const pt = e.touches?.[0] || e.changedTouches?.[0];
    if (state.firstFiveTouchMoves.length < 5 && pt) {
      const ts = state.touchStart;
      const dx = ts ? Math.round((pt.clientX - ts.x) * 10) / 10 : 0;
      const dy = ts ? Math.round((pt.clientY - ts.y) * 10) / 10 : 0;
      const dist = Math.round(Math.hypot(dx, dy) * 10) / 10;
      state.firstFiveTouchMoves.push({
        i: state.firstFiveTouchMoves.length + 1,
        dt: ts ? Math.round(e.timeStamp - ts.t) : 0,
        dx,
        dy,
        dist,
        cancelable: e.cancelable,
        defaultPrevented: e.defaultPrevented,
        scrollTop: getScrollTop(),
        tx: parseTx(state.downSlider),
      });
    }
    onTouch(e);
  }, { capture: false, passive: true });

  window.addEventListener('dragstart', (e) => {
    state.dragStarts += 1;
    record({ type: 'dragstart', t: Math.round(e.timeStamp), dt: state.downT != null ? Math.round(e.timeStamp - state.downT) : 0, wall: Date.now(), target: descEl(e.target) });
    pushLive('dragstart', true);
  }, { capture: true });

  window.addEventListener('contextmenu', (e) => {
    state.contextMenus += 1;
    record({ type: 'contextmenu', t: Math.round(e.timeStamp), dt: state.downT != null ? Math.round(e.timeStamp - state.downT) : 0, wall: Date.now(), target: descEl(e.target) });
    pushLive('contextmenu', true);
  }, { capture: true });

  window.addEventListener('click', (e) => {
    record({ type: 'click_capture', t: Math.round(e.timeStamp), dt: state.downT != null ? Math.round(e.timeStamp - state.downT) : 0, wall: Date.now(), target: descEl(e.target), defaultPrevented: e.defaultPrevented, detail: e.detail });
  }, { capture: true });

  window.addEventListener('click', (e) => {
    const info = { type: 'click', t: Math.round(e.timeStamp), dt: state.downT != null ? Math.round(e.timeStamp - state.downT) : 0, wall: Date.now(), target: descEl(e.target), defaultPrevented: e.defaultPrevented, detail: e.detail };
    state.clicks.push(info);
    record(info);
  }, { capture: false });

  for (const name of ['mousedown', 'mouseup']) {
    window.addEventListener(name, (e) => {
      record({ type: name, t: Math.round(e.timeStamp), dt: state.downT != null ? Math.round(e.timeStamp - state.downT) : 0, wall: Date.now(), target: descEl(e.target) });
    }, { capture: true, passive: true });
  }

  document.addEventListener('selectionchange', () => {
    const sel = window.getSelection();
    const text = sel ? sel.toString() : '';
    if (text.length > state.maxSelectionLen) {
      state.maxSelectionLen = text.length;
      state.maxSelectionText = text.slice(0, 120);
    }
    const perf = Math.round(performance.now() * 100) / 100;
    const rangeInfo = getSelectionRangeInfo();
    const entry = {
      perf,
      wall: Date.now(),
      collapsed: sel ? sel.isCollapsed : true,
      len: text.length,
      startOffset: rangeInfo ? rangeInfo.startOffset : null,
      endOffset: rangeInfo ? rangeInfo.endOffset : null,
      text: text.slice(0, 60),
    };
    state.selectionChanges.push(entry);
    record({ type: 'selectionchange', ...entry });
  }, { capture: true });

  window.addEventListener('scroll', () => {
    const st = getScrollTop();
    const delta = st - state.scrollStart;
    if (Math.abs(delta) > Math.abs(state.scrollMaxDelta)) state.scrollMaxDelta = delta;
  }, { capture: true, passive: true });

  for (const name of ['hashchange', 'popstate', 'pagehide']) {
    window.addEventListener(name, () => {
      const info = { type: name, wall: Date.now(), href: window.location.href, hash: window.location.hash, pathname: window.location.pathname };
      state.navChanges.push(info);
      record(info);
      pushLive(name, true);
    });
  }

  function ensureHelperNodes() {
    if (!document.body) return;
    // Radix <Dialog> marks siblings of its portal on document.body as aria-hidden="true".
    // Keep #__finger_cal_anchor inside the top-most open [role="dialog"] when one exists so
    // WebKit Accessibility always exposes it for exact viewport calibration!
    const dialogs = [...document.querySelectorAll('[role="dialog"]')].filter((d) => {
      const r = d.getBoundingClientRect();
      return r.width > 0 && r.height > 0;
    });
    const anchorHost = dialogs.length > 0 ? dialogs[dialogs.length - 1] : document.body;
    let a = document.getElementById('__finger_cal_anchor');
    if (!a) {
      a = document.createElement('div');
      a.id = '__finger_cal_anchor';
      a.textContent = 'FINGER_CAL_ANCHOR';
      a.style.cssText = 'position:fixed;top:4px;right:4px;font-size:10px;line-height:12px;opacity:0.15;pointer-events:none;z-index:2147483647;color:#888;user-select:none;-webkit-user-select:none;';
    }
    if (a.parentElement !== anchorHost) {
      anchorHost.appendChild(a);
    }
    if (!document.getElementById('__finger_probe_log')) {
      const p = document.createElement('pre');
      p.id = '__finger_probe_log';
      p.setAttribute('aria-hidden', 'true');
      p.style.cssText = 'position:fixed;left:-9999px;top:0;width:1px;height:1px;overflow:hidden;pointer-events:none;user-select:none;-webkit-user-select:none;';
      document.body.appendChild(p);
    }
  }

  function rectObj(r) {
    if (!r) return null;
    return {
      left: Math.round(r.left * 10) / 10,
      top: Math.round(r.top * 10) / 10,
      width: Math.round(r.width * 10) / 10,
      height: Math.round(r.height * 10) / 10,
      right: Math.round(r.right * 10) / 10,
      bottom: Math.round(r.bottom * 10) / 10,
    };
  }

  function findElement(cmd) {
    if (cmd.tabTarget) {
      const byAttr = document.querySelector('[data-inbox-filter="' + cmd.tabTarget + '"]');
      if (byAttr) return byAttr;
      const labels = cmd.tabTarget === 'all' ? ['全部', 'All'] : ['未读', 'Unread'];
      for (const btn of document.querySelectorAll('button, [role="tab"], [role="radio"]')) {
        const txt = (btn.textContent || '').trim();
        if (labels.some((l) => txt === l || txt.startsWith(l))) return btn;
      }
      return null;
    }
    if (!cmd.selector) return null;
    const all = [...document.querySelectorAll(cmd.selector)];
    if (cmd.textMatch) {
      const wants = Array.isArray(cmd.textMatch) ? cmd.textMatch : [cmd.textMatch];
      const match = all.find((el) => {
        const txt = (el.textContent || '').trim();
        const r = el.getBoundingClientRect();
        return r.width > 0 && r.height > 0 && wants.some((w) => txt === w || txt.includes(w));
      });
      return match || null;
    }
    const idx = Number.isInteger(cmd.selectorIndex) ? cmd.selectorIndex : 0;
    return all[idx] || null;
  }

  function getSelectionRangeInfo() {
    const s = window.getSelection ? window.getSelection() : null;
    if (!s || s.rangeCount === 0) return null;
    const r = s.getRangeAt(0);
    const txt = s.toString();
    const rects = [...r.getClientRects()].filter((x) => x.width > 0.5 && x.height > 0.5);
    const firstRect = rects.length ? rectObj(rects[0]) : rectObj(r.getBoundingClientRect());
    const lastRect = rects.length ? rectObj(rects[rects.length - 1]) : rectObj(r.getBoundingClientRect());
    const nodePath = (n) => {
      const parts = [];
      let cur = n;
      while (cur && cur !== document.body && parts.length < 8) {
        if (cur.nodeType === 3) {
          const idx = cur.parentNode ? [...cur.parentNode.childNodes].indexOf(cur) : 0;
          parts.unshift('#t' + idx);
        } else if (cur.nodeType === 1) {
          const mid = cur.getAttribute('data-message-id');
          if (mid) { parts.unshift('msg:' + mid); break; }
          const idx = cur.parentNode ? [...cur.parentNode.children].indexOf(cur) : 0;
          parts.unshift(cur.tagName.toLowerCase() + '[' + idx + ']');
        }
        cur = cur.parentNode;
      }
      return parts.join('/');
    };
    return {
      text: txt.slice(0, 120),
      len: txt.length,
      startPath: nodePath(r.startContainer),
      startOffset: r.startOffset,
      endPath: nodePath(r.endContainer),
      endOffset: r.endOffset,
      firstRect,
      lastRect,
      endHandleDom: lastRect ? { x: Math.round(lastRect.right * 10) / 10, y: Math.round((lastRect.bottom + 7) * 10) / 10 } : null,
      startHandleDom: firstRect ? { x: Math.round(firstRect.left * 10) / 10, y: Math.round((firstRect.top - 7) * 10) / 10 } : null,
    };
  }

  function findTargetPoint(el, part) {
    const r = el.getBoundingClientRect();
    const minSafeX = Math.max(r.left + 40, 48);
    const maxSafeX = Math.min(r.right - 20, window.innerWidth - 20);
    const wordLineMatch = /^wordLine(\d+)$/.exec(String(part || ''));
    if (wordLineMatch) {
      const wantIdx = Math.max(0, Number(wordLineMatch[1]) - 1);
      const paras = [...el.querySelectorAll('p, li')].filter((p) => {
        const pr = p.getBoundingClientRect();
        return pr.width > 10 && pr.height > 10 && (p.textContent || '').trim().length > 0;
      });
      const host = paras[Math.min(wantIdx, Math.max(0, paras.length - 1))] || el;
      const walker = document.createTreeWalker(host, NodeFilter.SHOW_TEXT);
      while (walker.nextNode()) {
        const node = walker.currentNode;
        const txt = node.textContent || '';
        // Pick the 3rd word (mid-line, away from paragraph start margin so iOS selects a single word cleanly)
        const words = [...txt.matchAll(/[A-Za-z0-9\u4e00-\u9fff]{4,}/g)];
        const m = words[Math.min(2, words.length - 1)] || words[0];
        if (!m) continue;
        const range = document.createRange();
        range.setStart(node, m.index);
        range.setEnd(node, m.index + m[0].length);
        const tr = range.getBoundingClientRect();
        if (tr.width > 6 && tr.height > 6) {
          const x = tr.left + tr.width * 0.5;
          const y = tr.top + tr.height * 0.5;
          const hit = document.elementFromPoint(x, y);
          return { x: Math.round(x * 10) / 10, y: Math.round(y * 10) / 10, word: m[0], hit: descEl(hit), hitInsideLink: Boolean(hit && hit.closest('a')) };
        }
      }
    }
    if (part === 'title') {
      const link = el.matches('a') ? el : el.querySelector('a');
      if (link) {
        const lr = link.getBoundingClientRect();
        const walker = document.createTreeWalker(link, NodeFilter.SHOW_TEXT);
        let textRect = null;
        while (walker.nextNode()) {
          const n = walker.currentNode;
          if (n.textContent && n.textContent.trim().length > 0) {
            const range = document.createRange();
            range.selectNodeContents(n);
            const tr = range.getBoundingClientRect();
            if (tr.width > 5 && tr.height > 5) { textRect = tr; break; }
          }
        }
        const box = textRect || lr;
        const x = Math.min(Math.max(box.left + Math.min(24, box.width * 0.35), 48), box.right - 6);
        const y = box.top + box.height * 0.5;
        const hit = document.elementFromPoint(x, y);
        return { x: Math.round(x * 10) / 10, y: Math.round(y * 10) / 10, hit: descEl(hit), hitInsideLink: Boolean(hit && hit.closest('a')) };
      }
    }
    if (part === 'empty') {
      const ys = [r.bottom - 10, r.bottom - 14, r.top + r.height * 0.78, r.top + r.height * 0.65, r.top + 8];
      const xFracs = [0.28, 0.42, 0.55, 0.68, 0.20, 0.80];
      for (const y of ys) {
        if (y <= r.top + 2 || y >= r.bottom - 2) continue;
        for (const f of xFracs) {
          const x = Math.min(Math.max(r.left + r.width * f, minSafeX), maxSafeX);
          const hit = document.elementFromPoint(x, y);
          if (hit && el.contains(hit) && !hit.closest('a, button')) {
            return { x: Math.round(x * 10) / 10, y: Math.round(y * 10) / 10, hit: descEl(hit), hitInsideLink: false };
          }
        }
      }
    }
    if (part === 'emptyRight') {
      const x = Math.min(r.right - 34, window.innerWidth - 28);
      const y = r.top + Math.min(20, r.height * 0.35);
      const hit = document.elementFromPoint(x, y);
      return { x: Math.round(x * 10) / 10, y: Math.round(y * 10) / 10, hit: descEl(hit), hitInsideLink: Boolean(hit && hit.closest('a')) };
    }
    if (part === 'right') {
      const x = Math.min(r.right - Math.min(40, r.width * 0.12), window.innerWidth - 36);
      const y = r.top + r.height * 0.5;
      const hit = document.elementFromPoint(x, y);
      return { x: Math.round(x * 10) / 10, y: Math.round(y * 10) / 10, hit: descEl(hit), hitInsideLink: Boolean(hit && hit.closest('a')) };
    }
    if (part === 'left') {
      const x = Math.max(r.left + 44, 56);
      const y = r.top + r.height * 0.5;
      const hit = document.elementFromPoint(x, y);
      return { x: Math.round(x * 10) / 10, y: Math.round(y * 10) / 10, hit: descEl(hit), hitInsideLink: Boolean(hit && hit.closest('a')) };
    }
    const x = r.left + r.width * 0.5;
    const y = r.top + r.height * 0.5;
    const hit = document.elementFromPoint(x, y);
    return { x: Math.round(x * 10) / 10, y: Math.round(y * 10) / 10, hit: descEl(hit), hitInsideLink: Boolean(hit && hit.closest('a')) };
  }

  function detectActiveTab() {
    const sel = document.querySelector('[data-inbox-filter][aria-selected="true"]');
    if (sel) return sel.getAttribute('data-inbox-filter');
    const checked = document.querySelector('[role="radio"][aria-checked="true"], [role="tab"][aria-selected="true"], button[aria-pressed="true"]');
    if (checked) return (checked.textContent || '').trim();
    return null;
  }

  function collectExtraPageState(cmd) {
    const dialogs = [...document.querySelectorAll('[role="dialog"]')].filter((d) => {
      const r = d.getBoundingClientRect();
      return r.width > 0 && r.height > 0;
    });
    const dialog = dialogs[dialogs.length - 1] || null;
    const toastEls = [...document.querySelectorAll('[role="status"], [data-toast], .fixed')].filter((el) => {
      const txt = (el.textContent || '').trim();
      return txt.includes('话题已结束') || txt.includes('Topic ended') || txt.includes('撤销') || txt.includes('Undo');
    });
    const undoBtn = [...document.querySelectorAll('button')].find((b) => {
      const txt = (b.textContent || '').trim();
      const r = b.getBoundingClientRect();
      return r.width > 0 && r.height > 0 && (txt === '撤销' || txt === 'Undo');
    });
    const catalogRows = [...document.querySelectorAll('.model-hub-catalog-row:not(.model-hub-catalog-row--locked) .model-hub-catalog-name')];
    const routeRows = [...document.querySelectorAll('.model-hub-route-list .model-hub-route-hop .model-hub-route-hop-name')];
    const orderRows = [...document.querySelectorAll('.model-hub-order-row--ordered .model-hub-order-name')];
    const projectRows = [...document.querySelectorAll('[data-project-id]')].map((el) => el.getAttribute('data-project-id'));
    const catalogScroll = document.querySelector('.model-hub-catalog-scroll');

    // Optional checkSliderSelector: inspect tx of a specific row even when tapping elsewhere!
    let checkSliderTx = null;
    if (cmd.checkSliderSelector) {
      const cEl = document.querySelector(cmd.checkSliderSelector);
      const { slider } = findSliderAndAction(cEl);
      checkSliderTx = parseTx(slider);
    }

    const swipeActionBtns = [...document.querySelectorAll('[data-topic-swipe-action]')].map((b) => {
      const flip = b.closest('[data-flip-id]');
      const side = b.closest('[data-swipe-side]');
      const wrap = side ? side.parentElement : null;
      return {
        flipId: flip ? flip.getAttribute('data-flip-id') : null,
        side: side ? side.getAttribute('data-swipe-side') : null,
        action: b.getAttribute('data-topic-swipe-action'),
        text: (b.textContent || '').trim(),
        ariaHidden: b.getAttribute('aria-hidden'),
        tabIndex: b.getAttribute('tabindex'),
        wrapScrollLeft: wrap ? Math.round(wrap.scrollLeft) : null,
        rect: rectObj(b.getBoundingClientRect()),
      };
    });
    const dialogActionLabels = dialog
      ? [...dialog.querySelectorAll('button, [role="menuitem"]')].map((b) => (b.textContent || '').trim()).filter(Boolean)
      : [];
    const activeEl = document.activeElement;
    const activeRow = activeEl ? activeEl.closest('[data-flip-id], [data-topic]') : null;
    const activeElementDesc = activeEl
      ? {
          desc: descEl(activeEl),
          insideRowId: activeRow ? (activeRow.getAttribute('data-flip-id') || activeRow.getAttribute('data-topic')) : null,
        }
      : null;

    const selBar = [...document.querySelectorAll('[role="toolbar"]')].find((tb) => !tb.hasAttribute('data-message-bar'));
    const todoBtn = selBar ? selBar.querySelector('[data-selection-todo]') : null;
    const keepBtn = selBar ? selBar.querySelector('[data-selection-kept]') : null;
    const firstItemBtn = selBar ? (selBar.querySelector('[data-selection-items] button') || [...selBar.querySelectorAll('button')].find((b) => /引用|Quote/.test(b.textContent || ''))) : null;
    const bubbleUnderBtn = (btn) => {
      if (!btn) return null;
      const br = btn.getBoundingClientRect();
      if (br.width <= 0 || br.height <= 0) return null;
      const stack = document.elementsFromPoint(br.left + br.width * 0.5, br.top + br.height * 0.5);
      for (const node of stack) {
        if (selBar && selBar.contains(node)) continue;
        const msgEl = node.closest ? node.closest('[data-message-id]') : null;
        if (msgEl) return msgEl.getAttribute('data-message-id');
      }
      return null;
    };
    const msgBarEl = document.querySelector('[data-message-bar]');
    const draftQuoteEl = document.querySelector('[data-draft-quote]');
    const curSel = window.getSelection ? window.getSelection() : null;
    const curSelText = curSel ? curSel.toString().trim() : '';
    if (curSelText.length > state.maxSelectionLen) {
      state.maxSelectionLen = curSelText.length;
      state.maxSelectionText = curSelText.slice(0, 120);
    }

    return {
      dialogCount: dialogs.length,
      dialogOpenCount: state.dialogOpenCount,
      dialogVisible: Boolean(dialog),
      dialogText: dialog ? (dialog.textContent || '').trim().slice(0, 160) : '',
      dialogActionLabels,
      activeElementDesc,
      selectionText: curSelText.slice(0, 80),
      maxSelectionLen: state.maxSelectionLen,
      maxSelectionText: state.maxSelectionText,
      draftQuoteText: draftQuoteEl ? (draftQuoteEl.textContent || '').trim().slice(0, 120) : '',
      selectionRange: getSelectionRangeInfo(),
      selectionToolbarVisible: Boolean(selBar),
      selectionToolbarElId: getToolbarElId(selBar),
      selectionToolbarRect: selBar ? rectObj(selBar.getBoundingClientRect()) : null,
      selectionToolbarTimeline: state.selectionToolbarTimeline,
      selectionChanges: state.selectionChanges,
      perfTimeOrigin: performance.timeOrigin,
      perfNow: Math.round(performance.now() * 100) / 100,
      underTodoBubbleId: bubbleUnderBtn(todoBtn),
      underKeepBubbleId: bubbleUnderBtn(keepBtn),
      underQuoteBubbleId: bubbleUnderBtn(firstItemBtn),
      messageBarVisible: Boolean(msgBarEl),
      messageBarEverOpened: Boolean(state.messageBarEverOpened || msgBarEl),
      messageBarOpenedDelayMs: state.messageBarOpenedAt && state.downWall ? state.messageBarOpenedAt - state.downWall : null,
      sheetTranslateY: dialog ? parseTranslateY(dialog) : 0,
      toastText: toastEls.length ? (toastEls[0].textContent || '').trim().slice(0, 120) : '',
      undoButtonVisible: Boolean(undoBtn),
      windowDragging: document.documentElement.hasAttribute('data-dragging'),
      dragOverlayCount: document.querySelectorAll('.model-hub-drag-overlay, [data-project-drag-preview]').length,
      catalogOrder: catalogRows.slice(0, 5).map((e) => (e.textContent || '').trim()),
      routeOrder: routeRows.map((e) => (e.textContent || '').trim()),
      orderOrder: orderRows.map((e) => (e.textContent || '').trim()),
      projectOrder: projectRows.slice(0, 5),
      catalogScrollTop: catalogScroll ? Math.round(catalogScroll.scrollTop) : null,
      checkSliderTx,
      swipeActionBtns,
    };
  }

  function handleCommand(cmd) {
    ensureHelperNodes();
    ensureMessageBarObserver();
    if (cmd.type === 'clear') {
      state.events = [];
      state.firstFiveTouchMoves = [];
      state.touchStart = null;
      state.downT = null;
      state.downWall = null;
      state.downRowId = null;
      state.downSlider = null;
      state.downAction = null;
      state.activePointer = false;
      state.maxAbsTx = 0;
      state.lastTx = 0;
      state.lastArmed = null;
      state.computedAtDown = null;
      state.scrollStart = getScrollTop();
      state.scrollMaxDelta = 0;
      state.dragStarts = 0;
      state.contextMenus = 0;
      state.selectionChanges = [];
      state.selectionToolbarTimeline = [];
      const curTb = getVisibleSelToolbar();
      state.selectionToolbarWasVisible = Boolean(curTb);
      state.selectionToolbarCurrentElId = getToolbarElId(curTb);
      state.maxSelectionLen = 0;
      state.maxSelectionText = '';
      state.dialogOpenCount = 0;
      state.dialogWasVisible = hasVisibleDialogNow();
      state.clicks = [];
      state.navChanges = [];
      state.messageBarEverOpened = false;
      state.messageBarOpenedAt = null;
      updateLogElement();
      return {
        ok: true,
        scrollTop: getScrollTop(),
        perfNow: Math.round(performance.now() * 100) / 100,
        perfTimeOrigin: performance.timeOrigin,
        wallMs: Date.now(),
      };
    }
    if (cmd.type === 'clockSync') {
      return {
        ok: true,
        perfNow: Math.round(performance.now() * 100) / 100,
        perfTimeOrigin: performance.timeOrigin,
        wallMs: Date.now(),
      };
    }
    if (cmd.type === 'scrollTop') {
      const sc = getScrollEl();
      if (sc) sc.scrollTop = Number(cmd.value || 0);
      return { ok: true, scrollTop: getScrollTop() };
    }
    if (cmd.type === 'historyBack') {
      setTimeout(() => window.history.back(), 30);
      return { ok: true };
    }
    if (cmd.type === 'inspect') {
      const el = findElement(cmd);
      if (el && cmd.ensureInView) {
        const r = el.getBoundingClientRect();
        if (r.top < 70 || r.bottom > window.innerHeight - 90) {
          el.scrollIntoView({ block: 'center', behavior: 'instant' });
        }
      }
      const calEl = document.getElementById('__finger_cal_anchor');
      const headerEl = document.querySelector('header');
      const firstLink = document.querySelector('[data-inbox-session-id] a, a[data-topic]');
      const dlgHeading = document.querySelector('[role="dialog"] h1, [role="dialog"] h2, [role="dialog"] h3');
      const targetRect = el ? rectObj(el.getBoundingClientRect()) : null;
      const point = el ? findTargetPoint(el, cmd.part || 'center') : null;
      const row = el ? (findRowFromTarget(el) || el) : null;
      const { flip, slider, action } = findSliderAndAction(row);
      const isUnread = row
        ? (row.hasAttribute('data-unread') || Boolean(row.querySelector('[data-inbox-unread-count], [data-unread-count]')))
        : null;
      const allInboxRows = [...document.querySelectorAll('[data-inbox-session-id]')];
      const rowIndex = row ? allInboxRows.indexOf(row) : -1;
      const badgeEl = row ? (row.querySelector('[data-inbox-unread-count]') || row.querySelector('[data-unread-count]') || row.querySelector('[data-topic-count]') || row.querySelector('.rounded-full')) : null;
      const rowBadgeText = badgeEl ? (badgeEl.textContent || '').trim() : '';
      const sideEl = flip ? flip.querySelector('[data-swipe-side="start"], [data-swipe-side="end"]') : null;
      const swipeSideMode = sideEl ? sideEl.getAttribute('data-swipe-mode') : null;
      const swipeSideLabel = sideEl ? (sideEl.textContent || '').trim() : '';
      const allRows = document.querySelectorAll('[data-inbox-session-id], a[data-topic]');
      const extra = collectExtraPageState(cmd);
      return {
        ok: true,
        href: window.location.href,
        hash: window.location.hash,
        pathname: window.location.pathname,
        viewport: {
          width: window.innerWidth,
          height: window.innerHeight,
          dpr: window.devicePixelRatio,
          vvTop: window.visualViewport ? window.visualViewport.offsetTop : 0,
          vvLeft: window.visualViewport ? window.visualViewport.offsetLeft : 0,
        },
        calAnchorRect: calEl ? rectObj(calEl.getBoundingClientRect()) : null,
        dialogTitleRect: dlgHeading ? rectObj(dlgHeading.getBoundingClientRect()) : null,
        dialogTitleText: dlgHeading ? (dlgHeading.textContent || '').trim() : null,
        headerRect: headerEl ? rectObj(headerEl.getBoundingClientRect()) : null,
        headerText: headerEl ? (headerEl.textContent || '').trim() : null,
        firstLinkRect: firstLink ? rectObj(firstLink.getBoundingClientRect()) : null,
        firstLinkText: firstLink ? (firstLink.textContent || '').trim() : null,
        activeTab: detectActiveTab(),
        rowCount: allRows.length,
        chatOpened: window.location.hash.startsWith('#/chat/')
          || window.location.pathname.startsWith('/chat/')
          || Boolean(document.querySelector('[data-testid="chat-detail"]')),
        scrollTop: getScrollTop(),
        scrollHeight: getScrollEl()?.scrollHeight ?? 0,
        clientHeight: getScrollEl()?.clientHeight ?? 0,
        touchStartScrollTop: state.touchStart ? state.touchStart.scrollTop : null,
        firstFiveTouchMoves: state.firstFiveTouchMoves,
        targetExists: Boolean(el),
        targetRect,
        point,
        rowUnread: isUnread,
        rowIndex,
        rowBadgeText,
        swipeSideMode,
        swipeSideLabel,
        sliderTx: parseTx(slider),
        sliderArmed: readArmed(action),
        flipTouchAction: flip ? getComputedStyle(flip).touchAction : null,
        maxAbsTx: state.maxAbsTx,
        lastTx: state.lastTx,
        lastArmed: state.lastArmed,
        scrollMaxDelta: state.scrollMaxDelta,
        dragStarts: state.dragStarts,
        contextMenus: state.contextMenus,
        selectionChanges: state.selectionChanges,
        clicks: state.clicks,
        navChanges: state.navChanges,
        computedAtDown: state.computedAtDown,
        events: state.events,
        probeLogLength: (document.getElementById('__finger_probe_log')?.textContent || '').length,
        ...extra,
      };
    }
    return { ok: false, error: 'unknown command: ' + cmd.type };
  }

  async function pollLoop() {
    while (true) {
      try {
        ensureHelperNodes();
        const res = await fetch('/__probe/poll?token=' + encodeURIComponent(token), { cache: 'no-store' });
        if (!res.ok) {
          await new Promise((r) => setTimeout(r, 250));
          continue;
        }
        const data = await res.json();
        if (data && data.cmd) {
          let result;
          try {
            result = handleCommand(data.cmd);
          } catch (err) {
            result = { ok: false, error: String(err && err.stack ? err.stack : err) };
          }
          await fetch('/__probe/reply?token=' + encodeURIComponent(token), {
            method: 'POST',
            headers: { 'content-type': 'application/json' },
            body: JSON.stringify({ id: data.cmd.id, result }),
          });
        }
      } catch {
        await new Promise((r) => setTimeout(r, 250));
      }
    }
  }

  window.__AVIBE_FINGER_PROBE__ = { state, handleCommand };
  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', ensureHelperNodes, { once: true });
  } else {
    ensureHelperNodes();
  }
  pollLoop();
  }
})();
`;

function renderEntryHtml(urlObj) {
  const to = urlObj.searchParams.get('to') || '/';
  const token = urlObj.searchParams.get('token') || '';
  const lang = urlObj.searchParams.get('lang') || '';
  const clear = urlObj.searchParams.get('clear') || '';
  const inboxTab = urlObj.searchParams.get('inboxTab') || '';
  const manual = urlObj.searchParams.get('manual') === '1';
  const safeHref = to.replace(/&/g, '&amp;').replace(/"/g, '&quot;');
  return `<!doctype html>
<html lang="en">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>Finger Entry</title>
</head>
<body style="font-family: -apple-system, sans-serif; padding: 32px; background: #eef6ff; margin: 0;">
  <div id="status" style="margin-bottom: 16px; font-size: 16px;">Entering fixture...</div>
  <a id="enter_link" href="${safeHref}" style="display:flex;align-items:center;justify-content:center;width:100%;height:260px;background:#2563eb;color:#fff;font-size:28px;font-weight:700;border-radius:16px;text-decoration:none;">ENTER_FIXTURE</a>
  <script>
  (function () {
    const token = ${JSON.stringify(token)};
    const to = ${JSON.stringify(to)};
    const lang = ${JSON.stringify(lang)};
    const clear = ${JSON.stringify(clear)};
    const inboxTab = ${JSON.stringify(inboxTab)};
    const manual = ${JSON.stringify(manual)};
    const key = '__finger_entered_' + token;
    let waitingResume = false;
    let justEntered = false;

    async function notifyBack() {
      if (waitingResume) return;
      waitingResume = true;
      document.getElementById('status').textContent = 'BACK_NAVIGATED';
      try {
        await fetch('/__probe/back?token=' + encodeURIComponent(token), {
          method: 'POST',
          headers: { 'content-type': 'application/json' },
          body: JSON.stringify({ backNavigated: true, wall: Date.now() }),
          keepalive: true,
        });
      } catch (e) {}
      if (manual) {
        waitingResume = false;
        return;
      }
      while (waitingResume) {
        try {
          const res = await fetch('/__probe/back_wait?token=' + encodeURIComponent(token), { cache: 'no-store' });
          if (res.ok) {
            const data = await res.json();
            if (data && data.resume) {
              waitingResume = false;
              window.location.href = to;
              return;
            }
          }
        } catch (e) {}
        await new Promise((r) => setTimeout(r, 150));
      }
    }

    // Handle bfcache restoration on Back swipe in WKWebView (never fire on initial load!).
    window.addEventListener('pageshow', function (ev) {
      if (ev.persisted || (!justEntered && sessionStorage.getItem(key) === '1')) {
        notifyBack();
      }
    });

    if (sessionStorage.getItem(key) === '1') {
      notifyBack();
      return;
    }
    justEntered = true;
    sessionStorage.setItem(key, '1');
    if (clear === '1') {
      try { localStorage.clear(); } catch (e) {}
    }
    if (lang) {
      try { localStorage.setItem('i18nextLng', lang); } catch (e) {}
    }
    if (inboxTab) {
      try { localStorage.setItem('vibe-remote:inbox-filter', JSON.stringify({ tab: inboxTab })); } catch (e) {}
    }
    if (!manual) {
      setTimeout(function () {
        window.location.href = to;
      }, 80);
    } else {
      document.getElementById('status').textContent = 'READY_TO_ENTER';
    }
  })();
  </script>
</body>
</html>`;
}

function renderForwardPageHtml(urlObj) {
  const token = urlObj.searchParams.get('token') || '';
  return `<!doctype html>
<html lang="en">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>Forward History Target</title>
</head>
<body style="font-family: -apple-system, sans-serif; padding: 32px; background: #fff3cd;">
  <h1 id="status">Forward Page</h1>
  <script>
  (function () {
    const token = ${JSON.stringify(token)};
    const key = '__finger_fwd_bounced_' + token;
    if (sessionStorage.getItem(key) !== '1') {
      sessionStorage.setItem(key, '1');
      setTimeout(function () {
        window.history.back();
      }, 120);
      return;
    }
    document.getElementById('status').textContent = 'FORWARD_NAVIGATED';
    fetch('/__probe/forward?token=' + encodeURIComponent(token), {
      method: 'POST',
      headers: { 'content-type': 'application/json' },
      body: JSON.stringify({ forwardNavigated: true, wall: Date.now() }),
      keepalive: true,
    }).catch(function () {});
  })();
  </script>
</body>
</html>`;
}

const mocksByName = new Map();

function startProxyForTarget(target) {
  const mock = target.mockMode === 'topic-swipe'
    ? createTopicSwipeMock(target.lang || 'zh')
    : target.mockMode === 'inbox-mark-unread'
      ? createInboxMarkUnreadMock(target.lang || 'zh')
      : target.mockMode === 'chat-todo'
        ? createChatTodoMock(target.lang || 'zh', false)
        : target.mockMode === 'chat-selection-lift'
          ? createChatTodoMock(target.lang || 'zh', true)
          : null;
  if (mock) mocksByName.set(target.name, mock);

  const server = http.createServer(async (req, res) => {
    const urlObj = new URL(req.url, `http://127.0.0.1:${target.proxyPort}`);

    if (urlObj.pathname === '/__entry') {
      res.writeHead(200, { 'content-type': 'text/html; charset=utf-8', 'cache-control': 'no-store' });
      res.end(renderEntryHtml(urlObj));
      return;
    }

    if (urlObj.pathname === '/__forward_page') {
      res.writeHead(200, { 'content-type': 'text/html; charset=utf-8', 'cache-control': 'no-store' });
      res.end(renderForwardPageHtml(urlObj));
      return;
    }

    if (urlObj.pathname === '/__probe/client.js') {
      res.writeHead(200, { 'content-type': 'application/javascript; charset=utf-8', 'cache-control': 'no-store' });
      res.end(PROBE_CLIENT_JS);
      return;
    }

    if (urlObj.pathname === '/__probe/poll') {
      const token = urlObj.searchParams.get('token') || '';
      const session = getSession(token);
      session.ready = true;
      session.lastSeenAt = Date.now();
      if (session.pollRes) {
        try { sendJson(session.pollRes, 200, { cmd: null }); } catch {}
        session.pollRes = null;
      }
      session.pollRes = res;
      req.on('close', () => {
        if (session.pollRes === res) session.pollRes = null;
      });
      const keepalive = setTimeout(() => {
        if (session.pollRes === res) {
          session.pollRes = null;
          sendJson(res, 200, { cmd: null });
        }
      }, 20000);
      res.on('finish', () => clearTimeout(keepalive));
      dispatchNextCmd(session);
      return;
    }

    if (urlObj.pathname === '/__probe/reply' && req.method === 'POST') {
      const token = urlObj.searchParams.get('token') || '';
      const session = getSession(token);
      session.lastSeenAt = Date.now();
      const body = JSON.parse(await readBody(req) || '{}');
      const waiter = session.inflight.get(body.id);
      if (waiter) {
        session.inflight.delete(body.id);
        waiter.resolve(body.result);
      }
      sendJson(res, 200, { ok: true });
      return;
    }

    if (urlObj.pathname === '/__probe/live' && req.method === 'POST') {
      const token = urlObj.searchParams.get('token') || '';
      const session = getSession(token);
      session.lastSeenAt = Date.now();
      const body = JSON.parse(await readBody(req) || '{}');
      session.live = body;
      session.liveHistory.push(body);
      if (session.liveHistory.length > 80) session.liveHistory.shift();
      sendJson(res, 200, { ok: true });
      return;
    }

    if (urlObj.pathname === '/__probe/back' && req.method === 'POST') {
      const token = urlObj.searchParams.get('token') || '';
      const session = getSession(token);
      session.backNavigated = true;
      session.backAt = Date.now();
      sendJson(res, 200, { ok: true });
      return;
    }

    if (urlObj.pathname === '/__probe/back_wait') {
      const token = urlObj.searchParams.get('token') || '';
      const session = getSession(token);
      if (session.backResumePending) {
        session.backResumePending = false;
        sendJson(res, 200, { resume: true });
        return;
      }
      if (session.backWaitRes) {
        try { sendJson(session.backWaitRes, 200, { resume: false }); } catch {}
        session.backWaitRes = null;
      }
      session.backWaitRes = res;
      req.on('close', () => {
        if (session.backWaitRes === res) session.backWaitRes = null;
      });
      const keepalive = setTimeout(() => {
        if (session.backWaitRes === res) {
          session.backWaitRes = null;
          sendJson(res, 200, { resume: false });
        }
      }, 15000);
      res.on('finish', () => clearTimeout(keepalive));
      return;
    }

    if (urlObj.pathname === '/__probe/forward' && req.method === 'POST') {
      const token = urlObj.searchParams.get('token') || '';
      const session = getSession(token);
      session.forwardNavigated = true;
      session.forwardAt = Date.now();
      sendJson(res, 200, { ok: true });
      return;
    }

    if (mock && mock.handle(req, res, urlObj)) {
      return;
    }

    if (urlObj.pathname.startsWith('/api/')) {
      sendJson(res, 503, { error: 'No backend in this fixture' });
      return;
    }

    // For SPA deep links (like /projects or /chat/...) on HTML document requests,
    // serve `/` from Vite (matching support.ts) so Vite's backend proxy rules never intercept them.
    const accept = String(req.headers.accept || '');
    const isSpaDoc =
      req.method === 'GET'
      && accept.includes('text/html')
      && !urlObj.pathname.startsWith('/e2e/')
      && !urlObj.pathname.startsWith('/@')
      && !urlObj.pathname.includes('.');
    const upstreamPath = isSpaDoc ? `/${urlObj.search}` : req.url;

    const headers = { ...req.headers, host: `127.0.0.1:${target.vitePort}`, 'accept-encoding': 'identity' };
    const upstream = http.request({
      hostname: '127.0.0.1',
      port: target.vitePort,
      path: upstreamPath,
      method: req.method,
      headers,
    }, (upRes) => {
      const ctype = String(upRes.headers['content-type'] || '');
      const isHtml = ctype.includes('text/html');
      if (!isHtml) {
        res.writeHead(upRes.statusCode || 200, upRes.headers);
        upRes.pipe(res);
        return;
      }
      const chunks = [];
      upRes.on('data', (c) => chunks.push(c));
      upRes.on('end', () => {
        let html = Buffer.concat(chunks).toString('utf8');
        const tag = '<script src="/__probe/client.js"></script>';
        if (html.includes('<head>')) {
          html = html.replace('<head>', `<head>\n    ${tag}`);
        } else {
          html = `${tag}\n${html}`;
        }
        const outHeaders = { ...upRes.headers };
        delete outHeaders['content-length'];
        delete outHeaders['content-encoding'];
        outHeaders['cache-control'] = 'no-store';
        res.writeHead(upRes.statusCode || 200, outHeaders);
        res.end(html);
      });
    });
    upstream.on('error', (err) => {
      res.writeHead(502, { 'content-type': 'text/plain' });
      res.end(`Upstream Vite (${target.name}:${target.vitePort}) error: ${err.message}`);
    });
    req.pipe(upstream);
  });

  server.listen(target.proxyPort, '127.0.0.1', () => {
    console.log(`[harness] proxy ${target.name}: http://127.0.0.1:${target.proxyPort} -> Vite :${target.vitePort} (mock=${target.mockMode || 'none'})`);
  });
  return server;
}

const allResults = [];

function writeSummary() {
  fs.writeFileSync(path.join(outDir, 'summary.json'), JSON.stringify({ generatedAt: new Date().toISOString(), results: allResults }, null, 2));
  const lines = [
    '# Real-Finger iOS Simulator Results',
    '',
    '| Case | Version | Surface | Label | Action | maxAbsTx | txAfter | checkTx | During live | Scroll Δ | Chat / Fwd / Back | Dialog / Toast / Order | `pointercancel`? | Notes |',
    '| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |',
  ];
  for (const r of allResults) {
    const cancelEv = (r.events || []).find((e) => e.type === 'pointercancel');
    const upEv = (r.events || []).find((e) => e.type === 'pointerup');
    const moveCount = (r.events || []).filter((e) => e.type === 'pointermove').length;
    const cancelDesc = cancelEv ? `YES @${cancelEv.dt}ms (m=${moveCount})` : `no (m=${moveCount}, up=${upEv ? upEv.dt + 'ms' : 'none'})`;
    const navFlags = [
      r.chatOpened ? 'CHAT' : null,
      r.forwardNavigated ? 'FWD' : null,
      r.backNavigated ? 'BACK' : null,
    ].filter(Boolean).join(',') || 'none';
    const stateParts = [];
    if (r.dialogVisible) stateParts.push('dlg:YES');
    if (r.toastText) stateParts.push(`toast:${r.toastText.slice(0, 24)}`);
    if (r.undoButtonVisible) stateParts.push('undo:YES');
    if (r.catalogOrder && r.catalogOrder.length) stateParts.push(`cat:[${r.catalogOrder.slice(0, 3).join(',')}]`);
    if (r.routeOrder && r.routeOrder.length) stateParts.push(`rte:[${r.routeOrder.join(',')}]`);
    if (r.orderOrder && r.orderOrder.length) stateParts.push(`ord:[${r.orderOrder.join(',')}]`);
    if (r.projectOrder && r.projectOrder.length) stateParts.push(`prj:[${r.projectOrder.slice(0, 3).join(',')}]`);
    if (r.dragOverlayCount > 0 || r.windowDragging) stateParts.push(`ovl=${r.dragOverlayCount},drag=${r.windowDragging}`);
    const duringStr = r.duringLive
      ? `tx=${r.duringLive.tx ?? '?'},drag=${r.duringLive.windowDragging},ovl=${r.duringLive.dragOverlayCount},shY=${r.duringLive.sheetTranslateY}`
      : '—';
    const notes = [];
    if (r.hitMismatch) notes.push(`HIT_MISMATCH(${r.hitMismatch})`);
    if (r.outcome) notes.push(r.outcome);
    if (r.mockStats) {
      if ((r.mockStats.archiveCalls || []).length || (r.mockStats.restoreCalls || []).length) {
        notes.push(`arch=[${(r.mockStats.archiveCalls || []).join(',')}],rest=[${(r.mockStats.restoreCalls || []).join(',')}]`);
      }
      if ((r.mockStats.markUnreadCalls || []).length || (r.mockStats.markReadCalls || []).length) {
        notes.push(`unread=[${(r.mockStats.markUnreadCalls || []).join(',')}],read=[${(r.mockStats.markReadCalls || []).join(',')}]`);
      }
    }
    if (r.rowBadgeText !== undefined && r.rowBadgeText !== '') {
      stateParts.push(`badge:${r.rowBadgeText}`);
    }
    if (r.rowIndex !== undefined && r.rowIndex >= 0) {
      stateParts.push(`idx:${r.rowIndex}`);
    }
    if (r.swipeSideLabel) {
      stateParts.push(`side:${r.swipeSideLabel}`);
    }
    if (r.error) notes.push(`ERR:${r.error}`);
    lines.push(
      `| \`${r.caseId}\` | ${r.version} | ${r.surface} | ${r.label} | ${r.actionKind || 'drag'} | ${r.maxAbsTx}px | ${r.sliderTxAfter ?? '?'}px | ${r.checkSliderTx ?? '—'} | ${duringStr} | ${r.scrollDelta}px | ${navFlags} | ${stateParts.join(' ')} | ${cancelDesc} | ${notes.join('; ')} |`,
    );
  }
  fs.writeFileSync(path.join(outDir, 'summary.md'), lines.join('\n') + '\n');

  // If results carry angle/bucket metadata, also emit an aggregated angle table.
  const bucketed = allResults.filter((r) => r.bucket);
  if (bucketed.length > 0) {
    const groupsMap = new Map();
    for (const r of bucketed) {
      if (!groupsMap.has(r.bucket)) groupsMap.set(r.bucket, []);
      groupsMap.get(r.bucket).push(r);
    }
    const alines = [
      '# Swipe-Angle Measurement Summary',
      '',
      '| Bucket | N | Back | BOTH (fault) | Open L (`tx<=-70`) | Open R (`tx>=70`) | Closed (`tx==0`) | Chat | Marked | Moved (`|maxTx|>=5`) | `pointercancel` | `pointerup` other | Hit mismatch | Scroll px (min/med/max) | Sample first-5 touchmoves (dt,dx,dy,d,c,p) |',
      '| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |',
    ];
    for (const [bucket, items] of groupsMap) {
      const n = items.length;
      const backCount = items.filter((x) => Boolean(x.backNavigated)).length;
      const edgeBeganCount = items.filter((x) => (x.edgePanEvents || []).some((e) => e.state === 'began')).length;
      const bothCount = items.filter((x) => (Boolean(x.backNavigated) || (x.edgePanEvents || []).some((e) => e.state === 'began')) && Math.abs(x.maxAbsTx ?? 0) >= 5).length;
      const openedL = items.filter((x) => !x.backNavigated && (x.sliderTxAfter ?? 0) <= -70).length;
      const openedR = items.filter((x) => !x.backNavigated && (x.sliderTxAfter ?? 0) >= 70).length;
      const closed = items.filter((x) => !x.backNavigated && Math.abs(x.sliderTxAfter ?? 999) < 2 && !x.chatOpened).length;
      const chatted = items.filter((x) => Boolean(x.chatOpened)).length;
      const marked = items.filter((x) => typeof x.unreadBefore === 'boolean' && typeof x.unreadAfter === 'boolean' && x.unreadBefore !== x.unreadAfter).length;
      const moved = items.filter((x) => Math.abs(x.maxAbsTx ?? 0) >= 5).length;
      const cancelled = items.filter((x) => (x.events || []).some((e) => e.type === 'pointercancel')).length;
      const puOther = items.filter((x) => {
        const evs = x.events || [];
        const pd = evs.find((e) => e.type === 'pointerdown');
        const pu = evs.find((e) => e.type === 'pointerup');
        if (!pd || !pu) return false;
        const downRow = pd.rowId || '';
        return Boolean(pu.target && downRow && !pu.target.includes(downRow) && (pu.target.includes('session=') || pu.target.includes('topic=') || pu.target.includes('flip=')));
      }).length;
      const missed = items.filter((x) => Boolean(x.hitMismatch) || Boolean(x.error)).length;
      const scrolls = items.map((x) => Math.abs(x.scrollDelta ?? 0)).sort((a, b) => a - b);
      const minS = scrolls[0] ?? 0;
      const medS = scrolls[Math.floor(scrolls.length / 2)] ?? 0;
      const maxS = scrolls[scrolls.length - 1] ?? 0;
      const sampleTm = (items[0]?.firstFiveTouchMoves || [])
        .map((m) => `m${m.i}(${m.dt}ms,${m.dx},${m.dy},d=${m.dist ?? '?'},c=${m.cancelable ? 1 : 0},p=${m.defaultPrevented ? 1 : 0})`)
        .join(' ');
      alines.push(`| ${bucket} | ${n} | ${backCount}/${n} (pan=${edgeBeganCount}/${n}) | ${bothCount}/${n} | ${openedL}/${n} | ${openedR}/${n} | ${closed}/${n} | ${chatted}/${n} | ${marked}/${n} | ${moved}/${n} | ${cancelled}/${n} | ${puOther}/${n} | ${missed}/${n} | ${minS}/${medS}/${maxS} | ${sampleTm || '—'} |`);
    }
    fs.writeFileSync(path.join(outDir, 'angle_summary.md'), alines.join('\n') + '\n');
  }
}

let lastNavState = null;
let edgePanEvents = [];
let nativeTouchEvents = [];

const controlServer = http.createServer(async (req, res) => {
  const urlObj = new URL(req.url, `http://127.0.0.1:${controlPort}`);
  try {
    if (urlObj.pathname === '/__probe/native_touch' && req.method === 'POST') {
      const ev = JSON.parse(await readBody(req) || '{}');
      if (!ev.wallMs) ev.wallMs = Date.now();
      if (nativeTouchEvents.length < 400) nativeTouchEvents.push(ev);
      sendJson(res, 200, { ok: true });
      return;
    }
    if (urlObj.pathname === '/__probe/nav_state' && req.method === 'POST') {
      lastNavState = JSON.parse(await readBody(req) || '{}');
      console.log(`[harness] NAV_STATE canGoBack=${lastNavState.canGoBack} backCount=${lastNavState.backCount} url=${lastNavState.url}`);
      sendJson(res, 200, { ok: true });
      return;
    }
    if (urlObj.pathname === '/__probe/edge_pan' && req.method === 'POST') {
      const ev = JSON.parse(await readBody(req) || '{}');
      ev.wall = Date.now();
      edgePanEvents.push(ev);
      console.log(`[harness] EDGE_PAN state=${ev.state} locX=${ev.locX} trX=${ev.trX} canGoBack=${ev.canGoBack}`);
      sendJson(res, 200, { ok: true });
      return;
    }
    if (urlObj.pathname === '/__health') {
      sendJson(res, 200, { ok: true, targets: targets.map((t) => t.name) });
      return;
    }
    if (urlObj.pathname === '/__plan') {
      sendJson(res, 200, config.plan);
      return;
    }
    if (urlObj.pathname === '/__reset_mock' && req.method === 'POST') {
      const body = JSON.parse(await readBody(req) || '{}');
      const m = mocksByName.get(body.target);
      if (m) m.reset();
      sendJson(res, 200, { ok: true, reset: Boolean(m) });
      return;
    }
    if (urlObj.pathname === '/__mock_stats') {
      const target = urlObj.searchParams.get('target') || '';
      const m = mocksByName.get(target);
      sendJson(res, 200, { ok: true, stats: m ? m.stats() : null });
      return;
    }
    if (urlObj.pathname === '/__openurl' && req.method === 'POST') {
      const body = JSON.parse(await readBody(req) || '{}');
      await runSimctl(['openurl', simulatorId, body.url]);
      sendJson(res, 200, { ok: true });
      return;
    }
    if (urlObj.pathname === '/__ready') {
      const token = urlObj.searchParams.get('token') || '';
      const s = getSession(token);
      sendJson(res, 200, {
        ready: s.ready,
        backNavigated: s.backNavigated,
        forwardNavigated: s.forwardNavigated,
        lastSeenAt: s.lastSeenAt,
      });
      return;
    }
    if (urlObj.pathname === '/__resume_from_back' && req.method === 'POST') {
      const body = JSON.parse(await readBody(req) || '{}');
      const s = getSession(body.token || '');
      s.backNavigated = false;
      s.ready = false;
      s.live = null;
      s.liveHistory = [];
      if (s.backWaitRes) {
        const r = s.backWaitRes;
        s.backWaitRes = null;
        sendJson(r, 200, { resume: true });
      } else {
        s.backResumePending = true;
      }
      sendJson(res, 200, { ok: true });
      return;
    }
    if (urlObj.pathname === '/__query' && req.method === 'POST') {
      const body = JSON.parse(await readBody(req) || '{}');
      const s = getSession(body.token);
      if (body.cmd && body.cmd.type === 'clear') {
        s.live = null;
        s.liveHistory = [];
        edgePanEvents = [];
        nativeTouchEvents = [];
      }
      if (s.forwardNavigated || s.backNavigated) {
        let liveMaxAbsTx = 0;
        let liveTms = [];
        for (const item of s.liveHistory) {
          if (Math.abs(item.maxAbsTx || 0) > Math.abs(liveMaxAbsTx)) liveMaxAbsTx = item.maxAbsTx;
          if (Array.isArray(item.firstFiveTouchMoves) && item.firstFiveTouchMoves.length > liveTms.length) {
            liveTms = item.firstFiveTouchMoves;
          }
        }
        sendJson(res, 200, {
          ok: true,
          targetExists: false,
          maxAbsTx: liveMaxAbsTx,
          firstFiveTouchMoves: liveTms,
          backNavigated: s.backNavigated,
          forwardNavigated: s.forwardNavigated,
          navState: lastNavState,
          edgePanEvents: [...edgePanEvents],
          nativeTouchEvents: [...nativeTouchEvents],
          live: s.live,
          duringCapture: s.duringCapture,
        });
        return;
      }
      const result = await sendCommandToPage(body.token, body.cmd, body.timeoutMs || 12000);
      sendJson(res, 200, {
        ...result,
        backNavigated: s.backNavigated,
        forwardNavigated: s.forwardNavigated,
        navState: lastNavState,
        edgePanEvents: [...edgePanEvents],
        nativeTouchEvents: [...nativeTouchEvents],
        live: s.live,
        duringCapture: s.duringCapture,
      });
      return;
    }
    if (urlObj.pathname === '/__arm_during' && req.method === 'POST') {
      const body = JSON.parse(await readBody(req) || '{}');
      const { caseId, token, delayMs } = body;
      const s = getSession(token);
      s.duringCapture = null;
      s.live = null;
      s.liveHistory = [];
      const timer = setTimeout(async () => {
        try {
          const liveBeforeShot = s.live ? { ...s.live } : null;
          const shot = await takeScreenshot(`${caseId}-during`);
          const liveAfterShot = s.live ? { ...s.live } : null;
          s.duringCapture = { shot, liveBeforeShot, liveAfterShot, capturedAt: Date.now() };
          console.log(`[harness] during-shot ${caseId}: tx=${liveBeforeShot?.tx ?? '?'} drag=${liveBeforeShot?.windowDragging ?? '?'} ovl=${liveBeforeShot?.dragOverlayCount ?? '?'} shY=${liveBeforeShot?.sheetTranslateY ?? '?'} (${shot.elapsedMs}ms)`);
        } catch (err) {
          s.duringCapture = { error: String(err) };
          console.error(`[harness] during-shot ${caseId} failed:`, err);
        }
      }, Math.max(100, Number(delayMs || 1000)));
      sendJson(res, 200, { ok: true, armedDelayMs: Number(delayMs || 1000) });
      void timer;
      return;
    }
    if (urlObj.pathname === '/__shot' && req.method === 'POST') {
      const body = JSON.parse(await readBody(req) || '{}');
      const shot = await takeScreenshot(body.name);
      sendJson(res, 200, { ok: true, shot });
      return;
    }
    if (urlObj.pathname === '/__result' && req.method === 'POST') {
      const body = JSON.parse(await readBody(req) || '{}');
      const m = mocksByName.get(body.version);
      if (m) body.mockStats = m.stats();
      allResults.push(body);
      fs.appendFileSync(path.join(outDir, 'results.jsonl'), JSON.stringify(body) + '\n');
      writeSummary();
      console.log(`[harness] RESULT ${body.caseId}: maxAbsTx=${body.maxAbsTx} txAfter=${body.sliderTxAfter} outcome=${body.outcome} fwd=${body.forwardNavigated} chat=${body.chatOpened} scroll=${body.scrollDelta}`);
      sendJson(res, 200, { ok: true });
      return;
    }
    sendJson(res, 404, { error: 'not found' });
  } catch (err) {
    console.error(`[harness] control error ${urlObj.pathname}:`, err);
    sendJson(res, 500, { ok: false, error: String(err && err.stack ? err.stack : err) });
  }
});

for (const t of targets) {
  startProxyForTarget(t);
}
controlServer.listen(controlPort, '127.0.0.1', () => {
  console.log(`[harness] control server listening on http://127.0.0.1:${controlPort} (sim=${simulatorId}, out=${outDir})`);
});
