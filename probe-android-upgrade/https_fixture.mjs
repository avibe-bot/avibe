#!/usr/bin/env node
import { createServer } from 'node:https';
import { readFile } from 'node:fs/promises';
import { extname, resolve } from 'node:path';

const certPath = process.env.TLS_CERT_PATH;
const keyPath = process.env.TLS_KEY_PATH;
const uiDistDir = resolve(process.env.UI_DIST_DIR || 'ui/dist');
const port = Number(process.env.HTTPS_PORT || 443);

if (!certPath || !keyPath) {
  throw new Error('TLS_CERT_PATH and TLS_KEY_PATH are required');
}

const [cert, key, indexHtml] = await Promise.all([
  readFile(certPath),
  readFile(keyPath),
  readFile(resolve(uiDistDir, 'index.html')),
]);

const CONTROL_ORIGIN = 'https://avibe.bot';
const AUTH_ORIGIN = 'https://auth.avibe.bot';
const WORKSTATION_ORIGIN = 'https://workstation.avibe.bot';
const SHARED_ORIGIN = 'https://shared.avibe.bot';

const instances = [
  {
    id: 'owner',
    name: 'Personal workstation',
    host: 'workstation.avibe.bot',
    url: WORKSTATION_ORIGIN,
    relationship: 'owner',
    owner_email: null,
    available: true,
    version: '3.3.0',
  },
  {
    id: 'shared',
    name: 'Shared workspace',
    host: 'shared.avibe.bot',
    url: SHARED_ORIGIN,
    relationship: 'shared',
    owner_email: 'owner@example.test',
    available: true,
    version: '3.3.0',
  },
  {
    id: 'away',
    name: 'Offline workstation',
    host: 'shared.avibe.bot',
    url: SHARED_ORIGIN,
    relationship: 'owner',
    owner_email: null,
    available: false,
    version: '3.2.14',
  },
];

const account = { id: 'account-normal', email: 'normal@example.test' };
const sessions = new Map();
let nextSessionId = 0;
let loginCard = false;
let notificationPreferences = { enabled: true, bots: true, sessions: true };
let instanceConfig = {
  version: 'v2',
  setup_completed: true,
  capabilities: { model_hub: { enabled: true } },
  model_hub: { enabled: true },
  mode: 'local',
  setup_state: { needs_setup: false },
  platforms: { primary: 'slack', enabled: [] },
  runtime: {},
  agents: {
    codex: { enabled: true, cli_path: 'codex' },
    claude: { enabled: true, cli_path: 'claude' },
  },
  agent: { default_cwd: '/fixture/work' },
  language: 'en',
};

const projects = {
  projects: [{
    id: 'proj-1',
    scope_id: 'scope-1',
    display_name: 'Workspace',
    folder_path: '/fixture/workspace',
    created_at: '2026-12-25T00:00:00Z',
    last_active_at: null,
    archived: false,
    capabilities: { can_chat: true, has_folder: true },
  }],
  sessions: {},
};

const bots = {
  ok: true,
  bots: [{
    handle: 'main',
    display_name: 'Vibey',
    avatar: { kind: 'mascot' },
    role: "The user's main Bot and first point of contact.",
    agent_name: 'main',
    session_id: 'ses_main',
    builtin: true,
  }],
};

const agents = {
  ok: true,
  agents: [
    { name: 'codex', backend: 'codex', enabled: true },
    { name: 'claude', backend: 'claude', enabled: true },
  ],
  default_agent_name: 'codex',
};

const assetTypes = {
  '.js': 'text/javascript; charset=utf-8',
  '.mjs': 'text/javascript; charset=utf-8',
  '.css': 'text/css; charset=utf-8',
  '.svg': 'image/svg+xml',
  '.woff2': 'font/woff2',
  '.png': 'image/png',
  '.json': 'application/json; charset=utf-8',
  '.html': 'text/html; charset=utf-8',
  '.ico': 'image/x-icon',
};

const stats = {
  codeRequests: 0,
  passwordSignIns: 0,
  callbacks: 0,
  mobileSessionReads: 0,
  authenticatedMobileReads: 0,
  instanceSessionReads: 0,
  authenticatedInstanceReads: 0,
  notificationPrefUpdates: 0,
  instanceSignOuts: 0,
  sessionIdsSeen: [],
  recentRequests: [],
};

function record(host, method, path, status, sessionKey) {
  const entry = { at: new Date().toISOString(), host, method, path, status, hasSession: Boolean(sessionKey) };
  stats.recentRequests.push(entry);
  if (stats.recentRequests.length > 200) stats.recentRequests.shift();
  console.log(`[https] ${host} ${method} ${path} -> ${status} (session=${sessionKey || 'none'})`);
}

function getCookie(req, name) {
  const raw = req.headers.cookie || '';
  for (const part of raw.split(';')) {
    const trimmed = part.trim();
    if (trimmed.startsWith(`${name}=`)) return trimmed.slice(name.length + 1);
  }
  return null;
}

async function readJson(req) {
  let body = '';
  for await (const chunk of req) {
    body += chunk;
    if (body.length > 65536) throw new Error('body too large');
  }
  return body ? JSON.parse(body) : {};
}

const server = createServer({ cert, key }, async (req, res) => {
  const host = (req.headers.host || 'avibe.bot').split(':')[0].toLowerCase();
  const url = new URL(req.url || '/', `https://${host}`);
  const path = url.pathname;
  const sessionKey = getCookie(req, 'fixture_account');
  const session = sessionKey ? sessions.get(sessionKey) : null;

  const sendJson = (status, data, extraHeaders = {}) => {
    record(host, req.method, path, status, session ? sessionKey : null);
    res.writeHead(status, {
      'Content-Type': 'application/json; charset=utf-8',
      'Cache-Control': 'no-store',
      ...extraHeaders,
    });
    res.end(JSON.stringify(data));
  };

  if (path === '/__fixture/login-card') {
    loginCard = url.searchParams.get('on') === '1';
    return sendJson(200, { loginCard });
  }
  // An Avibe whose web session has ended sends its visitor to avibe.bot's card.
  if (loginCard && req.method === 'GET' && host === 'workstation.avibe.bot' && !path.startsWith('/api') && !path.includes('.')) {
    record(host, req.method, path, 302, null);
    res.writeHead(302, { Location: `${CONTROL_ORIGIN}/login?next=${encodeURIComponent('/')}` });
    return res.end();
  }
  // The card and the two pages are the live ones: GET only, without cookies.
  if (loginCard && req.method === 'GET' && host === 'avibe.bot' && !path.startsWith('/api/')) {
    const live = await fetch(CONTROL_ORIGIN + req.url, { headers: { accept: req.headers.accept || '*/*', 'user-agent': req.headers['user-agent'] || '' } });
    const data = Buffer.from(await live.arrayBuffer());
    record(host, req.method, path, live.status, null);
    res.writeHead(live.status, { 'Content-Type': live.headers.get('content-type') || 'text/plain', 'Cache-Control': 'no-store' });
    return res.end(data);
  }

  if (req.method === 'GET' && path === '/__fixture/state') {
    return sendJson(200, { stats, notificationPreferences, activeSessions: sessions.size });
  }

  // Control plane (avibe.bot) and auth provider (auth.avibe.bot)
  if (host === 'avibe.bot' || host === 'auth.avibe.bot') {
    let body = {};
    if (req.method === 'POST' || req.method === 'PUT' || req.method === 'PATCH') {
      try {
        body = await readJson(req);
      } catch {
        return sendJson(400, { error: 'bad_json' });
      }
    }
    if (path === '/api/config/auth' && req.method === 'GET') {
      return sendJson(200, {
        supabase_url: AUTH_ORIGIN,
        supabase_anon_key: 'fixture-public-key',
      });
    }
    if (path.startsWith('/auth/v1/')) {
      if (req.headers.cookie) return sendJson(400, { error: 'unexpected_cookie' });
      if (path === '/auth/v1/otp' && req.method === 'POST') {
        stats.codeRequests++;
        // The real one needs a few seconds until the mail is on its way; the address field stands there meanwhile.
        await new Promise((done) => setTimeout(done, 5000));
        return sendJson(200, {});
      }
      if (path === '/auth/v1/verify' && req.method === 'POST') {
        console.log(`[https] a code came: ${body.token}`);
        if (body.token !== '654321') return sendJson(403, { code: 403, error_code: 'otp_expired', msg: 'Token has expired or is invalid' });
        return sendJson(200, { access_token: 'fixture-normal', refresh_token: 'fixture-refresh' });
      }
      if (path === '/auth/v1/token' && req.method === 'POST') {
        stats.passwordSignIns++;
        if (body.email !== account.email || body.password !== 'fixture-password') {
          return sendJson(400, { error_code: 'invalid_credentials' });
        }
        return sendJson(200, {
          access_token: 'fixture-normal',
          refresh_token: 'fixture-refresh',
        });
      }
      return sendJson(404, { error: 'not_found' });
    }
    if (path === '/auth/callback' && req.method === 'POST') {
      stats.callbacks++;
      if (body.access_token !== 'fixture-normal' || body.refresh_token !== 'fixture-refresh') {
        return sendJson(401, { error: 'unauthorized' });
      }
      const id = `sess-${++nextSessionId}`;
      sessions.set(id, { id, account });
      stats.sessionIdsSeen.push(id);
      return sendJson(200, { ok: true }, {
        'Set-Cookie': `fixture_account=${id}; Domain=avibe.bot; Secure; HttpOnly; SameSite=Lax; Path=/; Max-Age=86400`,
      });
    }
    if (path === '/api/mobile/session' && req.method === 'GET') {
      stats.mobileSessionReads++;
      if (!session) return sendJson(401, { error: 'unauthorized' });
      stats.authenticatedMobileReads++;
      return sendJson(200, { account: session.account, instances });
    }
    if (path === '/api/mobile/session' && req.method === 'DELETE') {
      if (sessionKey) sessions.delete(sessionKey);
      return sendJson(200, { ok: true }, {
        'Set-Cookie': 'fixture_account=; Domain=avibe.bot; Secure; HttpOnly; SameSite=Lax; Path=/; Max-Age=0',
      });
    }
    return sendJson(404, { error: 'not_found' });
  }

  // Instance hosts (workstation.avibe.bot / shared.avibe.bot)
  res.setHeader('Cache-Control', 'no-store');
  if (path === '/api/events' && req.method === 'GET') {
    record(host, req.method, path, 200, session ? sessionKey : null);
    res.writeHead(200, { 'Content-Type': 'text/event-stream', 'Cache-Control': 'no-cache' });
    res.write(': idle\n\n');
    const keepalive = setInterval(() => {
      if (!res.destroyed) res.write(': ping\n\n');
    }, 15000);
    req.on('close', () => clearInterval(keepalive));
    return;
  }

  if (path === '/auth/logout' && req.method === 'POST') {
    stats.instanceSignOuts++;
    return sendJson(200, { ok: true });
  }

  if (path === '/api/session' && req.method === 'GET') {
    stats.instanceSessionReads++;
    if (!session) return sendJson(401, { authenticated: false });
    stats.authenticatedInstanceReads++;
    return sendJson(200, {
      remote: true,
      authenticated: true,
      authorization_state: 'current',
      instance_kind: 'personal',
      instance_role: 'owner',
      author_id: session.account.id,
      capabilities: { is_instance_owner: true, can_read_instance: true, can_chat: true },
    });
  }

  if (path === '/api/config') {
    if (req.method === 'POST' || req.method === 'PUT' || req.method === 'PATCH') {
      const body = await readJson(req).catch(() => ({}));
      instanceConfig = { ...instanceConfig, ...body };
      return sendJson(200, instanceConfig);
    }
    return sendJson(200, instanceConfig);
  }

  if (path === '/api/notifications/preferences') {
    if (req.method === 'POST' || req.method === 'PUT' || req.method === 'PATCH') {
      const body = await readJson(req).catch(() => ({}));
      notificationPreferences = { ...notificationPreferences, ...body };
      stats.notificationPrefUpdates++;
      return sendJson(200, { ok: true, preferences: notificationPreferences });
    }
    return sendJson(200, { ok: true, preferences: notificationPreferences });
  }

  if (path === '/api/csrf-token') return sendJson(200, { csrf_token: 'fixture' });
  if (path.startsWith('/api/projects') || path.startsWith('/api/workbench/projects-bootstrap')) return sendJson(200, projects);
  if (path.startsWith('/api/topic-list/search')) return sendJson(200, { rows: [] });
  if (path.startsWith('/api/topic-list/page')) return sendJson(200, { rows: [], total: 0, next: null, unread: 0 });
  if (path.startsWith('/api/topic-list')) return sendJson(200, { projects: projects.projects, root: { rows: [], total: 0, next: null, unread: 0 }, open: {}, unread_projects: {} });
  if (path.startsWith('/api/sessions')) return sendJson(200, { sessions: [] });
  if (path.startsWith('/api/agents')) return sendJson(200, agents);
  if (path === '/api/bots') return sendJson(200, bots);
  if (path.startsWith('/api/inbox')) return sendJson(200, { sessions: [], next_cursor: null, unread_by_session: {}, unread: {} });
  if (path === '/api/home/preferences') return sendJson(200, { ok: true, preferences: { setup_later_on: null, setup_not_needed: [], tip_hidden_on: null, tips_enabled: true } });
  if (path === '/api/remote-access/status') return sendJson(200, { ok: true, enabled: true, paired: true, running: true });
  if (path === '/api/web-push/status') return sendJson(200, { ok: true, configured: false, public_key: '', subscription_count: 0 });
  if (path.startsWith('/api/vault/requests')) return sendJson(200, { ok: true, requests: [] });
  if (path.startsWith('/api/devices/requests/pending')) return sendJson(200, { requests: [] });
  if (path === '/api/todos') return sendJson(200, { todos: [], struck_today: [], server_time: new Date().toISOString() });
  if (path === '/api/keeps') return sendJson(200, { keeps: [] });
  if (path === '/status') return sendJson(200, { state: 'running' });
  if (path.startsWith('/api/version')) return sendJson(200, { current: '3.3.0', latest: '3.3.0', has_update: false, build: { kind: 'package' } });
  if (path.startsWith('/api/')) return sendJson(200, {});

  // Static files or SPA fallback
  if (path !== '/' && !path.endsWith('/')) {
    const candidate = resolve(uiDistDir, `.${path}`);
    if (candidate.startsWith(uiDistDir)) {
      const content = await readFile(candidate).catch(() => null);
      if (content) {
        record(host, req.method, path, 200, session ? sessionKey : null);
        res.writeHead(200, { 'Content-Type': assetTypes[extname(candidate)] || 'application/octet-stream' });
        res.end(content);
        return;
      }
    }
  }

  record(host, req.method, path, 200, session ? sessionKey : null);
  res.writeHead(200, { 'Content-Type': 'text/html; charset=utf-8' });
  res.end(indexHtml);
});

server.listen(port, '0.0.0.0', () => {
  console.log(`HTTPS fixture listening on 0.0.0.0:${port} serving ${uiDistDir}`);
});
