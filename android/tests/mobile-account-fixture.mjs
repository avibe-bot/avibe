import { createServer } from 'node:http';

// Synthetic provider and control plane. Only route names and status codes reach the log.
const origin = 'http://127.0.0.1:48652';
const rows = [
  { id: 'owner', name: 'Personal workstation', host: '127.0.0.1', url: 'http://127.0.0.1:48651', relationship: 'owner', owner_email: null, available: true },
  { id: 'shared', name: 'Shared workspace', host: '127.0.0.1', url: 'http://127.0.0.1:48654', relationship: 'shared', owner_email: 'owner@example.test', available: true },
  { id: 'organization', name: 'Organization lab', host: '127.0.0.1', url: 'http://127.0.0.1:48654', relationship: 'shared', owner_email: null, available: true },
  { id: 'away', name: 'Offline workstation', host: '127.0.0.1', url: 'http://127.0.0.1:48654', relationship: 'owner', owner_email: null, available: false },
];
const account = (kind) => ({ id: `account-${kind}`, email: `${kind}@example.test` });
const testAccounts = new Set(['code', 'password', 'mfa', 'recovery', 'empty', 'passkey', 'enroll']);
const accountFromEmail = (email) => typeof email === 'string' && email.endsWith('@example.test')
  && testAccounts.has(email.split('@')[0]) ? email.split('@')[0] : null;
const sessions = new Map();
let nextSession = 0;
const server = createServer(async (req, res) => {
  const path = new URL(req.url, origin).pathname;
  const finish = (status, data, headers = {}) => {
    console.log(`${req.method} ${path} ${status}`);
    res.writeHead(status, { 'Content-Type': 'application/json', 'Cache-Control': 'no-store', ...headers });
    res.end(JSON.stringify(data));
  };
  let body = {};
  if (req.method === 'POST') {
    try {
      let text = '';
      for await (const chunk of req) {
        text += chunk;
        if (text.length > 4096) return finish(413, {});
      }
      body = JSON.parse(text);
    } catch {
      return finish(400, {});
    }
  }
  const sessionKey = req.headers.cookie?.match(/(?:^|; )fixture_account=([^;]+)/)?.[1];
  const session = sessions.get(sessionKey);
  if (path.startsWith('/auth/v1/') && req.headers.cookie) return finish(400, {});
  if (path === '/api/config/auth' && req.method === 'GET') {
    return finish(200, { supabase_url: origin, supabase_anon_key: 'fixture-public-key' });
  }
  if (path === '/auth/v1/otp' && accountFromEmail(body.email)) return finish(200, {});
  if (path === '/auth/v1/verify' || path === '/auth/v1/token') {
    const kind = accountFromEmail(body.email);
    if (!kind || (path.endsWith('/verify') ? body.token !== '123456' : body.password !== 'fixture-password')) {
      return finish(400, { error_code: path.endsWith('/verify') ? 'otp_expired' : 'invalid_credentials' });
    }
    return finish(200, { access_token: `fixture-${kind}`, refresh_token: 'fixture-refresh' });
  }
  if (path === '/auth/callback' && req.method === 'POST') {
    const kind = typeof body.access_token === 'string' ? body.access_token.slice('fixture-'.length) : '';
    if (!testAccounts.has(kind) || body.refresh_token !== 'fixture-refresh') return finish(401, {});
    const key = String(++nextSession);
    sessions.set(key, { kind, verified: !['mfa', 'recovery', 'passkey', 'enroll'].includes(kind) });
    return finish(200, {}, { 'Set-Cookie': `fixture_account=${key}; HttpOnly; SameSite=Lax; Max-Age=3600; Path=/` });
  }
  if (path === '/api/mobile/session' && req.method === 'DELETE') {
    if (req.headers.origin !== origin) return finish(403, {});
    sessions.delete(sessionKey);
    return finish(200, { ok: true }, { 'Set-Cookie': 'fixture_account=; HttpOnly; SameSite=Lax; Max-Age=0; Path=/' });
  }
  if (path === '/api/mobile/session' && req.method === 'GET') {
    if (!session) return finish(401, {});
    if (!session.verified) {
      const gate = session.kind === 'enroll' ? 'enroll' : 'challenge';
      const methods = session.kind === 'passkey' ? ['passkey'] : gate === 'enroll' ? [] : ['totp', 'passkey'];
      return finish(403, { error: 'two_factor_required', gate, methods, email: account(session.kind).email });
    }
    return finish(200, { account: account(session.kind), instances: session.kind === 'empty' ? [] : rows });
  }
  if (path === '/api/two-factor/verify' && req.method === 'POST') {
    if (!session || session.kind === 'enroll' || req.headers.origin !== origin) return finish(403, {});
    if (body.method === 'totp' ? body.code !== '654321' : body.method !== 'recovery' || body.code !== 'fixture-recovery') {
      return finish(400, { error: 'invalid' });
    }
    session.verified = true;
    return finish(200, { ok: true });
  }
  return finish(404, {});
});
server.listen(48652, '127.0.0.1');
