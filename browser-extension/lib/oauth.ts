import { base64url, utf8 } from './encoding';

interface Authorization {
  authorize: URL;
  token: URL;
  clientId: string;
  redirectUri: string;
}

export async function authorizeAccount(config: Authorization, launch: (details: chrome.identity.WebAuthFlowDetails) => Promise<string | undefined>) {
  const state = base64url(crypto.getRandomValues(new Uint8Array(32)));
  const verifier = base64url(crypto.getRandomValues(new Uint8Array(32)));
  const challenge = base64url(new Uint8Array(await crypto.subtle.digest('SHA-256', utf8.encode(verifier))));
  const url = new URL(config.authorize);
  url.search = new URLSearchParams({ response_type: 'code', client_id: config.clientId, redirect_uri: config.redirectUri,
    state, code_challenge: challenge, code_challenge_method: 'S256' }).toString();
  const returned = await launch({ url: url.href, interactive: true });
  if (!returned) throw new Error('Account sign-in was closed');
  const actual = new URL(returned);
  const callback = new URL(config.redirectUri);
  const code = actual.searchParams.get('code');
  if (actual.origin !== callback.origin || actual.pathname !== callback.pathname || actual.hash || actual.username || actual.password ||
      actual.searchParams.getAll('state').length !== 1 || actual.searchParams.get('state') !== state ||
      actual.searchParams.getAll('code').length !== 1 || !code || actual.searchParams.has('error')) throw new Error('Invalid account callback');
  const response = await fetch(config.token, { method: 'POST', credentials: 'omit', redirect: 'error', cache: 'no-store',
    headers: { 'Content-Type': 'application/json' }, signal: AbortSignal.timeout(10_000),
    body: JSON.stringify({ client_id: config.clientId, redirect_uri: config.redirectUri, code, code_verifier: verifier }) });
  if (!response.ok) throw new Error('Account exchange failed');
  return response.json() as Promise<unknown>;
}
