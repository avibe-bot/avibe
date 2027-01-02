import { createHash, createECDH, hkdfSync, randomBytes, createCipheriv } from 'node:crypto';
import assert from 'node:assert/strict';

const publicKey = createECDH('prime256v1').generateKeys().toString('base64url');
const sha256 = value => createHash('sha256').update(value).digest('hex');
const endpoint = 'https://avibe.bot/api/push/apns/';
let binding, provider, subscription;
const registrations = new Set();
const requests = [];

// RFC 8291 sender for the fresh public key returned by the actual WebView bridge.
function envelope(quiet, device = false, test = false) {
  const { keys } = subscription;
  const receiver = Buffer.from(keys.p256dh, 'base64url');
  const sender = createECDH('prime256v1');
  const pub = sender.generateKeys();
  const salt = randomBytes(16);
  const derive = (key, salt, info, n) => Buffer.from(hkdfSync('sha256', key, salt, info, n));
  const ikm = derive(sender.computeSecret(receiver), Buffer.from(keys.auth, 'base64url'),
    Buffer.concat([Buffer.from('WebPush: info\0'), receiver, pub]), 32);
  const cipher = createCipheriv('aes-128-gcm', derive(ikm, salt, 'Content-Encoding: aes128gcm\0', 16),
    derive(ikm, salt, 'Content-Encoding: nonce\0', 12));
  const body = JSON.stringify(test ? {
    title: 'Test notification', body: 'Foreground test', tag: 'web-push-test', url: '/inbox',
  } : device ? {
    title: 'New device', body: 'A new device signed in', tag: 'new-device:fixture',
    url: '/settings/remote-access', session_id: 'ses-workspace-notices',
  } : {
    title: 'Fixture partner', body: quiet ? 'Updated words' : 'Hello from the fixture',
    url: '/chat/ses_main?msg=msg_1&from=notification', tag: 'session:ses_main', session_id: 'ses_main', message_id: 'msg_1', quiet,
  });
  const ct = Buffer.concat([salt, Buffer.from([0, 0, 16, 0, 65]), pub, cipher.update(`${body}\x02`), cipher.final(), cipher.getAuthTag()]);
  return { v: '1', kid: subscription.endpoint.slice(endpoint.length), ct: ct.toString('base64url') };
}

export function relay(req, path, body, verified) {
  if (path === '/__fixture/push') return { requests, active: registrations.size, provider: !!provider,
    ...(subscription ? { message: envelope(false), quiet: envelope(true), device: envelope(false, true), test: envelope(false, false, true) } : {}) };
  const id = path.split('/')[5];
  const auth = req.headers.authorization;
  const op = path.split('/').at(-1);
  requests.push(`${req.method} ${op.length === 43 ? 'registration' : op}`);
  if (op === 'binding') {
    assert(verified && req.headers.origin === 'http://127.0.0.1:48652');
    assert.equal(auth?.split('.')[0], `AvibeInstallation ${id}`);
    if (binding) assert.equal(auth, binding.auth);
    if (!binding || body.bind_generation > binding.generation) {
      binding = { auth, id, generation: body.bind_generation, revoked: false };
      registrations.clear();
    }
    return { ok: true, installation_id: id, bind_generation: binding.generation, provider: provider ?? null,
      active_registration_ids: [...registrations] };
  }
  assert.equal(auth, binding.auth);
  assert.equal(req.headers.cookie, undefined);
  const base = { ok: true, installation_id: binding.id };
  if (op === 'revoke') {
    assert.equal(body.through_bind_generation, binding.generation);
    registrations.clear();
    provider = undefined;
    binding.revoked = true;
    return { ...base, revoked: true, through_bind_generation: binding.generation };
  }
  if (req.method === 'DELETE') {
    registrations.delete(op);
    return { ...base, revoked: true, registration_id: op };
  }
  if (binding.revoked) return { ok: false, error: { code: 'stale_generation' } };
  if (op === 'provider') {
    assert.equal(req.method, 'PATCH');
    assert.equal(body.topic, 'bot.avibe.android');
    assert.equal(body.environment, 'production');
    provider = { ...base, topic: body.topic, environment: body.environment, provider_generation: body.provider_generation,
      device_token_sha256: sha256(body.device_token), invalid: false };
    return provider;
  }
  assert.equal(req.method, 'PUT');
  assert.equal(body.bind_generation, binding.generation);
  assert.equal(body.vapid_key_sha256, sha256(Buffer.from(publicKey, 'base64url')));
  assert(provider);
  registrations.add(op);
  return { ...base, registration_id: op, endpoint: endpoint + op, bind_generation: binding.generation,
    vapid_key_sha256: body.vapid_key_sha256 };
}

export function instance(req, path, body) {
  if (path.endsWith('/vapid-public-key')) return { ok: true, public_key: publicKey };
  if (path.endsWith('/status')) return { ok: true, configured: true, public_key: publicKey,
    current_subscription_enabled: !!subscription, subscription_count: subscription ? 1 : 0 };
  if (req.method === 'DELETE') {
    subscription = undefined;
    return { ok: true, disabled: true };
  }
  assert.equal(body.device_label, 'Android App');
  assert(registrations.has(body.subscription.endpoint.slice(endpoint.length)));
  subscription = body.subscription;
  return { ok: true, accepted: true };
}
