import { decodeBase64url, decodeUtf8, utf8 } from './encoding';

export interface LanCandidate { host: string; port: number; expires: number }

export interface InstancePin {
  id: string;
  origin: string;
  bindingId: string;
  keyVersion: number;
  publicKey: string;
  localCandidate?: { port: number; expires: number };
  lanCandidates?: LanCandidate[];
}

function localOrigin(host: string, port: number): string {
  if (!Number.isInteger(port) || port < 1024 || port > 65535) throw new Error('Invalid local port');
  return `http://${host}:${port}`;
}

export function loopbackOrigin(port: number): string { return localOrigin('127.0.0.1', port); }

export function lanOrigin(host: string, port: number): string {
  if (!/^(?:0|[1-9]\d{0,2})(?:\.(?:0|[1-9]\d{0,2})){3}$/.test(host)) throw new Error('Invalid LAN host');
  const octets = host.split('.').map(Number);
  const [first, second] = octets;
  if (octets.join('.') !== host || octets.some((part) => part > 255) || !(first === 10 || (first === 172 && second! >= 16 && second! <= 31) ||
      (first === 192 && second === 168))) throw new Error('Invalid LAN host');
  return localOrigin(host, port);
}

export function currentLocalCandidate(pin: InstancePin, now = Date.now() / 1000) {
  return pin.localCandidate && pin.localCandidate.expires > now ? pin.localCandidate : undefined;
}

export function withoutLanCandidates(pin: InstancePin): InstancePin {
  const { lanCandidates: _lan, ...identity } = pin;
  return identity;
}

export function routeFingerprint(pin?: InstancePin): string {
  return JSON.stringify([pin?.localCandidate?.port, pin?.lanCandidates?.map(({ host, port }) => [host, port])]);
}

export function matchesPin(pin: InstancePin, instance: InstancePin): boolean {
  return pin.id === instance.id && pin.origin === instance.origin && pin.bindingId === instance.bindingId &&
    pin.keyVersion === instance.keyVersion && pin.publicKey === instance.publicKey;
}

export function asObject(input: unknown): Record<string, unknown> {
  if (input === null || typeof input !== 'object' || Array.isArray(input)) throw new Error('Expected an object');
  return input as Record<string, unknown>;
}

export function asString(value: unknown): string {
  if (typeof value !== 'string' || !value.length) throw new Error('Expected a nonempty string');
  return value;
}

export function asInteger(value: unknown): number {
  if (typeof value !== 'number' || !Number.isSafeInteger(value) || value < 1) throw new Error('Expected a positive integer');
  return value;
}

export function httpsOrigin(value: unknown): string {
  const text = asString(value);
  const url = new URL(text);
  if (url.protocol !== 'https:' || url.origin !== text) throw new Error('Expected a canonical HTTPS origin');
  return text;
}

export function isManagedInstanceOrigin(origin: string, domain: string): boolean {
  const url = URL.parse(origin);
  const suffix = `-app.${domain}`;
  return Boolean(url && url.protocol === 'https:' && url.origin === origin && !url.port &&
    url.hostname.endsWith(suffix) && /^[a-z0-9](?:[a-z0-9-]{0,57}[a-z0-9])?$/.test(url.hostname.slice(0, -suffix.length)));
}

export type ManifestRoots = Readonly<Record<string, string>>;
export const manifestRootsAsset = 'manifest-roots.json';

interface ManifestAuthority {
  issuer: string;
  clientId: string;
  accountId: string;
  roots: ManifestRoots;
}

function decodeObject(encoded: string) {
  return asObject(JSON.parse(decodeUtf8.decode(decodeBase64url(encoded))));
}

export async function verifyManifest(compact: string, authority: ManifestAuthority, now = Date.now() / 1000) {
  const parts = compact.split('.');
  const [header, payload, signature] = parts;
  if (parts.length !== 3 || !header || !payload || !signature) throw new Error('Invalid compact JWS');
  const { typ, alg, kid, ...extra } = decodeObject(header);
  if (typ !== 'avibe-browser-manifest+jwt' || alg !== 'EdDSA' || typeof kid !== 'string' ||
      !Object.hasOwn(authority.roots, kid) || Object.keys(extra).length) {
    throw new Error('Untrusted manifest signer');
  }
  const publicKey = authority.roots[kid];
  if (publicKey === undefined) throw new Error('Invalid manifest root');
  const raw = decodeBase64url(publicKey);
  if (raw.length !== 32) throw new Error('Invalid manifest root');
  const root = await crypto.subtle.importKey('raw', raw, 'Ed25519', false, ['verify']);
  if (!await crypto.subtle.verify('Ed25519', root, decodeBase64url(signature), utf8.encode(`${header}.${payload}`))) {
    throw new Error('Invalid manifest signature');
  }
  const claims = decodeObject(payload);
  const issued = asInteger(claims.iat);
  const expires = asInteger(claims.exp);
  if (claims.v !== 1 || claims.iss !== authority.issuer || claims.aud !== authority.clientId ||
      claims.sub !== authority.accountId || issued > now + 10 || expires <= now - 10 ||
      expires <= issued || expires - issued > 300 || !Array.isArray(claims.instances)) {
    throw new Error('Invalid manifest claims');
  }
  const instances = new Map<string, InstancePin>();
  const origins = new Set<string>();
  for (const raw of claims.instances as unknown[]) {
    const entry = asObject(raw);
    const pin: InstancePin = {
      id: asString(entry.instance_id),
      origin: httpsOrigin(entry.origin),
      bindingId: asString(entry.binding_id),
      keyVersion: asInteger(entry.key_version),
      publicKey: asString(entry.public_key),
    };
    if (entry.local_candidate !== undefined) {
      const candidate = asObject(entry.local_candidate);
      const port = asInteger(candidate.port);
      const expiresAt = asInteger(candidate.exp);
      loopbackOrigin(port);
      if (Object.keys(candidate).length !== 2 || expiresAt <= issued || expiresAt > expires) {
        throw new Error('Invalid loopback candidate');
      }
      if (expiresAt > now) pin.localCandidate = { port, expires: expiresAt };
    }
    if (entry.lan_candidates !== undefined) {
      const candidates = entry.lan_candidates;
      if (!Array.isArray(candidates) || candidates.length === 0 || candidates.length > 2) throw new Error('Invalid LAN candidates');
      const hosts = new Set<string>();
      pin.lanCandidates = candidates.flatMap((raw: unknown) => {
        const candidate = asObject(raw);
        const host = asString(candidate.host);
        const port = asInteger(candidate.port);
        const exp = asInteger(candidate.exp);
        lanOrigin(host, port);
        if (Object.keys(candidate).length !== 3 || hosts.has(host) || exp <= issued || exp > expires || exp - issued > 180) {
          throw new Error('Invalid LAN candidate');
        }
        hosts.add(host);
        return exp > now ? [{ host, port, expires: exp }] : [];
      });
      if (!pin.lanCandidates.length) delete pin.lanCandidates;
    }
    if (decodeBase64url(pin.publicKey).length !== 32 || instances.has(pin.id) || origins.has(pin.origin)) {
      throw new Error('Ambiguous or invalid instance entry');
    }
    instances.set(pin.id, pin);
    origins.add(pin.origin);
  }
  return { instances, issued, expires };
}

export interface KnownPin {
  pin: InstancePin;
  // Preserve the latest verified observation across worker restarts, including changes awaiting approval.
  issued: number;
  retired: string[];
  pending?: InstancePin;
}

export function updateKnownPin(previous: KnownPin | undefined, pin: InstancePin, issued: number): KnownPin {
  if (!previous) return { pin, issued, retired: [] };
  const { retired } = previous;
  const current = previous.pending ?? previous.pin;
  if (issued < previous.issued || retired.includes(pin.bindingId)) throw new Error('Stale instance binding');
  if (pin.bindingId !== current.bindingId) {
    if (issued === previous.issued) throw new Error('Ambiguous instance binding');
    return { pin: previous.pin, pending: pin, issued, retired: [...retired, current.bindingId] };
  }
  if (pin.origin !== current.origin || pin.keyVersion < current.keyVersion ||
      (pin.keyVersion === current.keyVersion && pin.publicKey !== current.publicKey)) throw new Error('Invalid instance key change');
  if (previous.pending || pin.publicKey !== current.publicKey) return { pin: previous.pin, pending: pin, issued, retired };
  return { pin, issued, retired };
}
