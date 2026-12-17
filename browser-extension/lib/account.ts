import { asInteger, asObject, asString, httpsOrigin, manifestRootsAsset, type InstancePin, type ManifestRoots, verifyManifest } from './manifest-trust';
import { authorizeAccount } from './oauth';

const api = '/api/browser-extension';

export interface Account {
  id: string;
  email: string;
}

export interface AccountSession {
  account: Account;
  token: string;
  expiresAt: number;
}

export interface DirectoryEntry {
  id: string;
  name: string;
  origin: string;
  relationship: 'owner' | 'shared';
  available: boolean;
  linkable: boolean;
}

export interface AccountConfig {
  origin: string;
  clientId: string;
  roots?: ManifestRoots;
}

function account(raw: unknown): Account {
  const { id, email } = asObject(raw);
  return { id: asString(id), email: asString(email) };
}

export class ExpiredAccountError extends Error {}

export class AccountClient {
  private packagedRoots?: Promise<ManifestRoots>;

  constructor(private readonly config: AccountConfig) {}

  async signIn(): Promise<AccountSession> {
    const { origin, clientId } = this.config;
    const result = asObject(await authorizeAccount({
      authorize: new URL(`${api}/auth/authorize`, origin),
      token: new URL(`${api}/auth/exchange`, origin),
      clientId,
      redirectUri: chrome.identity.getRedirectURL('account'),
    }, (details) => chrome.identity.launchWebAuthFlow(details)));
    const lifetime = asInteger(result.expires_in);
    if (result.token_type !== 'Bearer' || lifetime > 30 * 86_400) throw new Error('Invalid extension account session');
    return { account: account(result.account), token: asString(result.access_token), expiresAt: Date.now() + lifetime * 1000 };
  }

  async directory(session: AccountSession): Promise<DirectoryEntry[]> {
    const result = asObject(await this.request(session, '/session'));
    if (account(result.account).id !== session.account.id || !Array.isArray(result.instances)) throw new Error('Account changed');
    const seen = new Set<string>();
    return (result.instances as unknown[]).map((raw) => {
      const row = asObject(raw);
      const id = asString(row.id);
      if (seen.has(id) || (row.relationship !== 'owner' && row.relationship !== 'shared') ||
          typeof row.available !== 'boolean' || typeof row.browser_linkable !== 'boolean') throw new Error('Invalid directory entry');
      seen.add(id);
      return { id, name: asString(row.name), origin: httpsOrigin(row.origin), relationship: row.relationship,
        available: row.available, linkable: row.browser_linkable };
    });
  }

  async manifest(session: AccountSession) {
    const { manifest } = asObject(await this.request(session, '/manifest'));
    const roots = this.config.roots ?? await (this.packagedRoots ??= this.loadPackagedRoots());
    return verifyManifest(asString(manifest), {
      issuer: this.config.origin, clientId: this.config.clientId, accountId: session.account.id, roots,
    });
  }

  private async loadPackagedRoots(): Promise<ManifestRoots> {
    const response = await fetch(chrome.runtime.getURL(manifestRootsAsset));
    if (!response.ok) throw new Error('Manifest roots unavailable');
    const roots = asObject(await response.json());
    return Object.fromEntries(Object.entries(roots).map(([kid, root]) => [kid, asString(root)]));
  }

  async assertion(session: AccountSession, pin: InstancePin, challenge: string, digest: string): Promise<string> {
    const payload = await this.request(session, `/instances/${encodeURIComponent(pin.id)}/assertion`, 'POST', {
      challenge, credential_digest: digest, binding_id: pin.bindingId, key_version: pin.keyVersion,
    });
    return asString(asObject(payload).assertion);
  }

  async signOut(session: AccountSession) {
    await this.request(session, '/session', 'DELETE');
  }

  private async request(session: AccountSession, path: string, method = 'GET', body?: object): Promise<unknown> {
    if (session.expiresAt <= Date.now()) throw new ExpiredAccountError('Sign-in expired');
    const response = await fetch(new URL(`${api}${path}`, this.config.origin), {
      method,
      headers: { Authorization: `Bearer ${session.token}`, ...(body && { 'Content-Type': 'application/json' }) },
      body: body && JSON.stringify(body),
      credentials: 'omit', redirect: 'error', cache: 'no-store', signal: AbortSignal.timeout(10_000),
    });
    if (response.status === 401) throw new ExpiredAccountError('Sign-in expired');
    if (!response.ok) throw new Error('Account service request failed');
    if (method !== 'DELETE') return response.json();
  }
}
