import { createServer } from 'node:http';
import { readFile } from 'node:fs/promises';
import { extname } from 'node:path';
import { usageReport } from './generated-download-fixture.mjs';

// Synthetic provider and control plane. Only route names and status codes reach the log.
const origin = 'http://127.0.0.1:48652';
const rows = [
  { id: 'owner', name: 'Personal workstation', host: '127.0.0.1', url: 'http://127.0.0.1:48651', relationship: 'owner', owner_email: null, available: true },
  { id: 'shared', name: 'Shared workspace', host: '127.0.0.1', url: 'http://127.0.0.1:48654', relationship: 'shared', owner_email: 'owner@example.test', available: true },
  { id: 'organization', name: 'Organization lab', host: '127.0.0.1', url: 'http://127.0.0.1:48654', relationship: 'shared', owner_email: null, available: true },
  { id: 'away', name: 'Offline workstation', host: '127.0.0.1', url: 'http://127.0.0.1:48654', relationship: 'owner', owner_email: null, available: false },
];
const account = (kind) => ({ id: `account-${kind}`, email: `${kind}@example.test` });
const testAccounts = new Set([
  'code', 'password', 'mfa', 'recovery', 'empty', 'passkey', 'enroll', 'weak',
  'totp', 'lost-proof', 'lost-code', 'normal',
]);
const accountFromEmail = (email) => typeof email === 'string' && email.endsWith('@example.test')
  && testAccounts.has(email.split('@')[0]) ? email.split('@')[0] : null;
const sessions = new Map();
const cookie = (req, name) => req.headers.cookie?.split('; ').find((value) => value.startsWith(`${name}=`))?.slice(name.length + 1);
const sessionKeyFor = (req) => cookie(req, 'fixture_account');
const verified = (req, session) => session && (!session.needsFactor || cookie(req, 'fixture_proof') === session.proof);
const storedCookie = (name, value, age = 3600) => `${name}=${value}; HttpOnly; SameSite=Lax; Max-Age=${age}; Path=/`;
const failAfterCallback = process.argv.includes('--fail-first-discovery');
const compatibilityChat = process.argv.includes('--compat-chat');
const compatibilityVoice = process.argv.includes('--compat-voice');
const push = process.argv.includes('--push') ? await import('./push/relay.mjs') : null;
const localNotifications = process.argv.includes('--local-notifications');
const compatibilityVisual = process.argv.includes('--compat-visual');
const changeRouteDuringLoad = process.argv.includes('--route-during-load');
const generatedDownloads = process.argv.includes('--generated-downloads');
const oversizeExport = process.argv.includes('--oversize-export');
const factorAccounts = new Set(['mfa', 'totp', 'recovery', 'lost-proof', 'passkey', 'enroll']);
const failFirstFactor = new Set(['code', 'password', 'mfa', 'enroll']);
const failSecondFactor = new Set(['totp', 'recovery']);
const observations = { grants: 0, callbacks: 0, discoveryFailures: 0, reads: 0, factorPosts: 0, sends: 0, signOuts: 0 };
const compatibilityObservations = { failedSignOutsWithSession: 0, signedOutReads: 0 };
const sentCodes = new Set();
const notificationListeners = new Set();
let unreadBySession = {};
let nextSession = 0;
let holdDiscovery = false;
let releaseDiscovery;
async function readJson(req) {
  let text = '';
  for await (const chunk of req) {
    text += chunk;
    if (text.length > 4096) throw new Error('fixture request too large');
  }
  return JSON.parse(text);
}

const server = createServer(async (req, res) => {
  const path = new URL(req.url, origin).pathname;
  const finish = (status, data, headers = {}) => {
    console.log(`${req.method} ${path} ${status}`);
    res.writeHead(status, { 'Content-Type': 'application/json', 'Cache-Control': 'no-store', ...headers });
    res.end(JSON.stringify(data));
  };
  let body = {};
  if (req.method === 'POST') {
    try { body = await readJson(req); } catch { return finish(400, {}); }
  }
  const sessionKey = sessionKeyFor(req);
  const session = sessions.get(sessionKey);
  if (push && path === '/__fixture/push/discovery') {
    if (req.method === 'POST') {
      holdDiscovery = body.hold === true;
      if (!holdDiscovery) releaseDiscovery?.();
    }
    return finish(200, { waiting: Boolean(releaseDiscovery) });
  }
  if (push && (path.startsWith('/api/push/apns/') || path === '/__fixture/push')) {
    if (req.method === 'PUT' || req.method === 'PATCH') body = await readJson(req);
    const result = push.relay(req, path, body, verified(req, session));
    return finish(result.ok === false ? 409 : 200, result);
  }
  if (req.method === 'GET' && path === '/__fixture/observations') {
    if (compatibilityChat) return finish(200, { ...observations, ...compatibilityObservations });
    if (failAfterCallback) return finish(200, observations);
  }
  if (localNotifications && req.method === 'POST' && path === '/__fixture/unread') {
    if (!Number.isInteger(body.count) || body.count < 0 || body.count > 9) return finish(400, {});
    unreadBySession = body.count ? { ses_main: body.count } : {};
    const event = { type: 'inbox.unread.changed', data: { unread_by_session: unreadBySession } };
    for (const listener of notificationListeners) {
      listener.write(`event: ${event.type}\ndata: ${JSON.stringify(event)}\n\n`);
    }
    return finish(200, { listeners: notificationListeners.size });
  }
  if (req.method === 'GET' && ['/privacy', '/account/delete'].includes(path)) {
    console.log(`GET ${path} 200`);
    res.writeHead(200, { 'Content-Type': 'text/html', 'Cache-Control': 'no-store' });
    const title = path === '/privacy' ? 'Fixture privacy policy' : 'Fixture account deletion';
    return res.end(`<meta name="viewport" content="width=device-width, initial-scale=1"><title>${title}</title><h1>${title}</h1>`);
  }
  if (path.startsWith('/auth/v1/') && req.headers.cookie) return finish(400, {});
  if (path === '/api/config/auth' && req.method === 'GET') {
    return finish(200, { supabase_url: origin, supabase_anon_key: 'fixture-public-key' });
  }
  if (path === '/auth/v1/otp' && accountFromEmail(body.email)) {
    observations.sends++;
    sentCodes.add(body.email);
    return finish(200, {});
  }
  if (path === '/auth/v1/verify' || path === '/auth/v1/token') {
    observations.grants++;
    const kind = accountFromEmail(body.email);
    if (!kind || (path.endsWith('/verify')
      ? body.token !== '123456' || !sentCodes.delete(body.email)
      : body.password !== 'fixture-password')) {
      // As the real provider answers: 403 for a wrong or expired code, 400 for a wrong password.
      return path.endsWith('/verify')
        ? finish(403, { code: 403, error_code: 'otp_expired', msg: 'Token has expired or is invalid' })
        : finish(400, { code: 400, error_code: 'invalid_credentials', msg: 'Invalid login credentials' });
    }
    return finish(200, {
      access_token: `fixture-${kind}`, refresh_token: 'fixture-refresh',
      ...(kind === 'weak' ? { weak_password: { reasons: ['length'] } } : {}),
    });
  }
  if (path === '/auth/callback' && req.method === 'POST') {
    observations.callbacks++;
    const kind = typeof body.access_token === 'string' ? body.access_token.slice('fixture-'.length) : '';
    if (!testAccounts.has(kind) || body.refresh_token !== 'fixture-refresh') return finish(401, {});
    const key = String(++nextSession);
    sessions.set(key, {
      kind,
      needsFactor: factorAccounts.has(kind),
      proof: `proof-${key}`,
      factorUsed: false,
      failReads: failAfterCallback && failFirstFactor.has(kind) ? (kind === 'code' ? 2 : 1) : 0,
    });
    if (failAfterCallback && kind === 'lost-code') return finish(503, {});
    return finish(200, {}, { 'Set-Cookie': storedCookie('fixture_account', key) });
  }
  if (path === '/api/mobile/session' && req.method === 'DELETE') {
    observations.signOuts++;
    if (req.headers.origin !== origin) return finish(403, {});
    if (compatibilityChat) {
      // Leave the old account's cookies valid on the server.
      if (verified(req, session)) compatibilityObservations.failedSignOutsWithSession++;
      return finish(503, {});
    }
    sessions.delete(sessionKey);
    return finish(200, { ok: true }, { 'Set-Cookie': [storedCookie('fixture_account', '', 0), storedCookie('fixture_proof', '', 0)] });
  }
  if (path === '/api/mobile/session' && req.method === 'GET') {
    observations.reads++;
    if (push && holdDiscovery && session) {
      // Let the signed-in bootstrap finish, then hold the tap's own discovery response.
      if (holdDiscovery === 'next') {
        await new Promise(resolve => { releaseDiscovery = resolve; });
        releaseDiscovery = undefined;
      } else holdDiscovery = 'next';
    }
    if (!session) {
      if (compatibilityChat) compatibilityObservations.signedOutReads++;
      return finish(401, {});
    }
    if (session.failReads > 0) {
      session.failReads--;
      observations.discoveryFailures++;
      return finish(503, {});
    }
    if (!verified(req, session)) {
      const gate = session.kind === 'enroll' ? 'enroll' : 'challenge';
      const methods = session.kind === 'passkey' ? ['passkey'] : gate === 'enroll' ? [] : ['totp', 'passkey'];
      return finish(403, { error: 'two_factor_required', gate, methods, email: account(session.kind).email });
    }
    return finish(200, { account: account(session.kind), instances: session.kind === 'empty' ? [] : rows });
  }
  if (path === '/api/two-factor/verify' && req.method === 'POST') {
    observations.factorPosts++;
    if (!session || session.kind === 'enroll' || req.headers.origin !== origin) return finish(403, {});
    if (body.method === 'totp' ? body.code !== '654321' : body.method !== 'recovery' || body.code !== 'fixture-recovery') {
      return finish(400, { error: 'invalid' });
    }
    if (session.factorUsed && body.method === 'recovery') return finish(400, { error: 'invalid' });
    session.factorUsed = true;
    if (failAfterCallback && session.kind === 'lost-proof') return finish(503, {});
    if (failAfterCallback && failSecondFactor.has(session.kind)) session.failReads = 1;
    return finish(200, { ok: true }, { 'Set-Cookie': storedCookie('fixture_proof', session.proof) });
  }
  return finish(404, {});
});
server.listen(48652, '127.0.0.1');

if (process.argv.includes('--workbench')) {
  const dist = new URL('../../ui/dist/', import.meta.url);
  const index = await readFile(new URL('index.html', dist));
  const { serveProduct, config } = await import('../../ui/e2e/workbench-general/support.ts');
  const routes = [];
  await serveProduct({
    route: async (pattern, handler) => {
      if (pattern !== '**/*') routes.unshift([pattern.slice(2), handler]);
    },
  });
  const chat = new Map();
  const chatSession = {
    id: 'ses_main', scope_id: 'fixture', title: 'Fixture chat', agent_id: 'agt-main', agent_name: 'main',
    agent_backend: 'codex', status: 'active', agent_status: 'idle', metadata: {},
  };
  const turnState = {
    foreground: 'idle', in_flight: false, native_turn_started: false, pending_input_count: 0,
    background_activities: [], pending_activity_output_count: 0, connection: 'connected',
  };
  const assetTypes = {
    '.js': 'text/javascript', '.css': 'text/css', '.svg': 'image/svg+xml',
    '.woff2': 'font/woff2', '.png': 'image/png', '.json': 'application/json',
  };
  createServer(async (req, res) => {
    const url = new URL(req.url, rows[0].url);
    const path = url.pathname;
    res.setHeader('Cache-Control', 'no-store');
    res.setHeader('Content-Security-Policy', "default-src 'self' data: blob:; script-src 'self' 'unsafe-inline'; connect-src 'self'; style-src 'self' 'unsafe-inline'; form-action 'self'; base-uri 'none'");
    const json = (value, status = 200) => {
      res.writeHead(status, { 'Content-Type': 'application/json' });
      res.end(JSON.stringify(value));
    };
    const session = sessions.get(sessionKeyFor(req));
    if (push && path.startsWith('/api/web-push/') && verified(req, session)) {
      return json(push.instance(req, path, req.method === 'GET' ? {} : await readJson(req)));
    }
    if (generatedDownloads && verified(req, session) && req.method === 'GET') {
      if (path === '/api/models/runtime/status') return json({ runtime: {
        contract_version: 23, enabled: true,
        manifest: { name: 'cliproxyapi', resolution: 'unresolved', assets: [] },
        status: { installed_version: 'fixture', verified: true, health: 'ok' },
      } });
      if (path === '/api/models/agents') return json({ agents: [] });
      if (path === '/api/models/sources') return json({ sources: [] });
      if (path === '/api/models/events') return json({ events: [] });
      if (path === '/api/models/hosted-tools') return json({ hosted_tools: { tools: [] } });
      if (path === '/api/models/usage') {
        const window = url.searchParams.get('window');
        const stress = oversizeExport && window === '30d';
        return json({ usage: usageReport(window, stress ? { sourceCount: 48, modelsPerSource: 18 } : {}) });
      }
      if (path === '/api/media/http-download-fixture') {
        console.log('GET /api/media/http-download-fixture 200');
        return res.writeHead(200, {
          'Content-Type': 'text/plain; charset=utf-8',
          'Content-Disposition': 'attachment; filename="server-evidence.txt"',
        }).end('Server attachment fixture: 下载🤖\n');
      }
      if (path === '/settings/models') return res.writeHead(200, { 'Content-Type': 'text/html' }).end(index);
    }
    if (generatedDownloads && verified(req, session) && path === '/api/models/migration/scan' && req.method === 'POST') {
      return json({ scan: { items: [] } });
    }
    if (compatibilityChat && verified(req, session)) {
      if (compatibilityVisual && path === '/api/bots') {
        return json({ ok: true, bots: [
          { handle: 'main', display_name: 'Vibey', avatar: { kind: 'mascot' }, role: 'Main Bot',
            agent_name: 'main', session_id: 'ses_main', builtin: true },
          { handle: 'review', display_name: 'Review Bot', avatar: null, role: 'Review Bot',
            agent_name: 'main', session_id: 'ses_review', builtin: false },
        ] });
      }
      if (compatibilityVoice && path === '/api/asr/status') {
        return json({ available: true, consent: 'granted', app_hold: true });
      }
      if (compatibilityVoice && path === '/api/cloud/token') {
        return json({ token: 'local-fixture', base_url: rows[0].url, expires_at: Date.now() / 1000 + 3600 });
      }
      if (compatibilityVoice && path === '/api/cloud/voice/dictations' && req.method === 'POST') {
        let bytes = 0;
        const chunks = [];
        for await (const chunk of req) {
          bytes += chunk.length;
          if (bytes > 2_000_000) return json({}, 413);
          chunks.push(chunk);
        }
        const body = Buffer.concat(chunks).toString('latin1');
        const sequence = Number(body.match(/name="sequence"\r\n\r\n(\d+)\r\n/)?.[1]);
        const final = /name="final"\r\n\r\ntrue\r\n/.test(body);
        if (!Number.isSafeInteger(sequence) || (!body.includes('RIFF') && !body.includes('name="finalize_only"'))) {
          return json({}, 400);
        }
        console.log('POST /api/cloud/voice/dictations 200');
        return final ? json({ text: 'Isolated fixture transcript.', cleanup: 'success' })
          : json({ receipt: `fixture-audio-${sequence}`, sequence });
      }
      let person = chat.get(session.kind);
      if (!person) {
        person = { messages: [], listeners: new Set() };
        chat.set(session.kind, person);
      }
      if (path === '/api/events' && req.method === 'GET') {
        res.writeHead(200, { 'Content-Type': 'text/event-stream' });
        res.write(': fixture\n\n');
        person.listeners.add(res);
        if (localNotifications) notificationListeners.add(res);
        res.on('close', () => {
          person.listeners.delete(res);
          notificationListeners.delete(res);
        });
        return;
      }
      if (localNotifications && path === '/api/inbox' && req.method === 'GET') {
        return json({ sessions: [], next_cursor: null, unread_by_session: unreadBySession });
      }
      if (path === '/api/sessions/ses_main/messages' && req.method === 'POST') {
        let body;
        try { body = await readJson(req); } catch { return json({}, 400); }
        if (typeof body.text !== 'string' || !body.text.trim()) return json({}, 400);
        const row = (type, text, metadata = {}) => ({
          id: `fixture-${person.messages.length + 1}-${type}`, session_id: chatSession.id,
          scope_id: chatSession.scope_id, type, author: type === 'result' ? 'agent' : 'user',
          source: type === 'result' ? 'agent' : 'user', platform: 'avibe',
          author_id: account(session.kind).id, text, content: {}, metadata, created_at: new Date().toISOString(),
        });
        const sent = row('user', body.text, body.metadata);
        const reply = row('result', 'Isolated fixture reply');
        person.messages.push(sent, reply);
        console.log('POST /api/sessions/ses_main/messages 200');
        json({ ok: true, id: sent.id });
        setTimeout(() => {
          for (const listener of person.listeners) {
            listener.write(`event: message.new\ndata: ${JSON.stringify({ type: 'message.new', data: reply })}\n\n`);
          }
        }, 250);
        return;
      }
      const chatId = /\/(ses_main|ses_review|ses_fresh)(?:\/|$)/.exec(path)?.[1];
      if (chatId && req.method === 'GET') {
        const active = chatId === 'ses_main' ? chatSession : { ...chatSession, id: chatId, title: 'Fixture chat' };
        const read = path.split('/').pop();
        if (read === active.id && !path.startsWith('/chat/')) return json({ ok: true, session: active });
        if (read === 'bootstrap') {
          if (compatibilityVisual && chatId === 'ses_fresh') await new Promise((resolve) => setTimeout(resolve, 9500));
          return json({
            session: active, capabilities: { can_chat: true }, config: config('en'),
            agents: [{ name: 'main', backend: 'codex', enabled: true }], default_agent_name: 'main',
            unread_count: 0, first_unread_message_id: null,
            messages: person.messages, queued: [], draft: { text: '', updated_at: null },
            next_after_id: null, next_before_id: null, turn_state: turnState,
          });
        }
        if (read === 'messages') return json({ messages: person.messages, next_after_id: null, next_before_id: null });
        if (read === 'turn-state') return json(turnState);
        if (read === 'activity') return json({ groups: [] });
        if (read === 'queue') return json({ queued: [] });
      }
      if (chatId && path === `/chat/${chatId}` && req.method === 'GET') {
        return res.writeHead(200, { 'Content-Type': 'text/html' }).end(index);
      }
    }
    if (req.method !== 'GET') return res.writeHead(405).end();
    if (changeRouteDuringLoad && path === '/fixture-delayed-image') {
      await new Promise((resolve) => setTimeout(resolve, 6000));
      return res.writeHead(204).end();
    }
    if (path === '/') {
      if (process.argv.includes('--slow-workbench')) await new Promise((resolve) => setTimeout(resolve, 5000));
      const page = changeRouteDuringLoad
        ? index.toString().replace('</body>', `
          <img src="/fixture-delayed-image" hidden alt="" />
          <script>
            history.replaceState(null, '', '/?fixture-route=changed');
            window.addEventListener('load', () => { document.documentElement.dataset.fixtureLoaded = 'true'; });
          </script>
          </body>`)
        : index;
      return res.writeHead(200, { 'Content-Type': 'text/html' }).end(page);
    }
    if (path === '/api/session') {
      if (!verified(req, session) || session.kind === 'empty') {
        return json({ authenticated: false }, 401);
      }
      return json({
        remote: false, authenticated: true, authorization_state: 'current', instance_kind: 'personal',
        instance_role: 'owner', author_id: account(session.kind).id,
        ...(generatedDownloads ? { capabilities: { is_instance_owner: true, can_read_instance: true, can_chat: true } } : {}),
      });
    }
    if (path === '/api/config') return json({ ...config('en'), setup_completed: true });
    for (const [pattern, handler] of routes) {
      const matches = pattern.endsWith('**') ? path.startsWith(pattern.slice(0, -2)) : path === pattern;
      if (!matches) continue;
      return handler({
        fulfill: ({ json: data, status = 200, headers = {}, body }) => data === undefined
          ? res.writeHead(status, headers).end(body)
          : json(data, status),
      });
    }
    const file = new URL(`.${path}`, dist);
    if (!file.href.startsWith(dist.href)) return res.writeHead(404).end();
    const content = await readFile(file).catch(() => null);
    if (!content) return res.writeHead(404).end();
    return res.writeHead(200, { 'Content-Type': assetTypes[extname(path)] || 'application/octet-stream' }).end(content);
  }).listen(48651, '127.0.0.1');
}
