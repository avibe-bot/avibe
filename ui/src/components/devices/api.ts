// The Devices pages' HTTP client: one function per route, answering with the views' own shapes
// (`./wire.ts` maps them). A refusal is thrown as `DevicesApiError` with the instance's code; a
// response that never arrived is thrown as `LostAnswer`, which is not a failure of the change.
import { apiFetch, withApiDeadline } from '@/lib/apiFetch';
import type { RemoteAccessSettings, RemoteAccessStatus, TunnelConnectivityDiagnostics, TunnelNetworkInterface } from '@/context/ApiContext';
import {
  activityFromWire, addressFromWire, connectionFromWire, devicesFromWire, passkeyFromWire, rebindFromWire, rebindUnavailable,
  signedOutFromWire, signInAttemptFromWire, waitingFromWire, type DevicesSnapshot,
} from './wire';
import type { Question } from './passkeyWay';
import type {
  AddressState, ConnectionSetting, ConnectionState, Device, DeviceActivity, DeviceFunction, PasskeyWay, RebindState,
  SignedOutDevice, SignInAttempt,
} from './types';

export class DevicesApiError extends Error {
  readonly status: number;
  readonly code: string;
  readonly body: Record<string, unknown>;

  constructor(status: number, code: string, body: Record<string, unknown>) {
    super(code);
    this.name = 'DevicesApiError';
    this.status = status;
    this.code = code;
    this.body = body;
  }
}

/** The request left and no answer came back: the outcome is not known. */
/** A status a gateway (Cloudflare's edge, a proxy) gives when the instance did not answer. */
const GATEWAY_STATUS = (status: number) => (status >= 502 && status <= 504) || (status >= 520 && status <= 530);

export class LostAnswer extends Error {
  constructor() {
    super('lost_answer');
    this.name = 'LostAnswer';
  }
}

/** An answer about a new device, and its switch: then the page says that it did not go through, and looks how it stands. */
const GUARD_DEADLINE_MS = 20_000;
const PREVIEW_DEADLINE_MS = 10_000;

async function postWithDeadline(path: string, signal?: AbortSignal): Promise<Record<string, unknown>> {
  try {
    return await withApiDeadline(PREVIEW_DEADLINE_MS, signal, (reqSignal) => post(path, {}, reqSignal));
  } catch (error) {
    if (error instanceof DevicesApiError) throw error;
    throw new LostAnswer();
  }
}

function raceWithSignal<T>(promise: Promise<T>, signal?: AbortSignal): Promise<T> {
  if (!signal) return promise;
  if (signal.aborted) {
    return Promise.reject(signal.reason ?? new DOMException('request aborted', 'AbortError'));
  }
  return new Promise<T>((resolve, reject) => {
    const onAbort = () => reject(signal.reason ?? new DOMException('request aborted', 'AbortError'));
    signal.addEventListener('abort', onAbort, { once: true });
    promise.then(
      (value) => {
        signal.removeEventListener('abort', onAbort);
        resolve(value);
      },
      (error) => {
        signal.removeEventListener('abort', onAbort);
        reject(error);
      },
    );
  });
}

async function call<T = Record<string, unknown>>(
  path: string,
  init: { method?: string; body?: unknown; headers?: Record<string, string>; signal?: AbortSignal; unanswered?: 'fail' } = {},
): Promise<{ status: number; body: T }> {
  const headers: Record<string, string> = {
    ...(init.headers ?? {}),
    ...(init.body === undefined ? {} : { 'Content-Type': 'application/json' }),
  };
  let response: Response;
  try {
    response = await raceWithSignal(
      apiFetch(path, {
        method: init.method ?? 'GET',
        headers: Object.keys(headers).length > 0 ? headers : undefined,
        body: init.body === undefined ? undefined : JSON.stringify(init.body),
        cache: 'no-store',
        ...(init.signal ? { signal: init.signal } : {}),
        ...(init.unanswered ? { unanswered: init.unanswered } : {}),
      }),
      init.signal,
    );
  } catch {
    throw new LostAnswer();
  }
  let body: Record<string, unknown> = {};
  try {
    const parsed: unknown = await raceWithSignal(response.json(), init.signal);
    if (parsed && typeof parsed === 'object') body = parsed as Record<string, unknown>;
  } catch {
    // A truncated or non-JSON answer to a successful status is a lost answer. So is a gateway's own
    // error page: Cloudflare answers 502–504 or 520–530 in HTML when the instance's answer did not
    // reach it (a tunnel that was just stopped, by this very request or otherwise). The instance's
    // own refusals are JSON, and stay refusals.
    if (init.signal?.aborted || response.ok || GATEWAY_STATUS(response.status)) throw new LostAnswer();
  }
  if (!response.ok) {
    // A gateway's own JSON (Cloudflare's problem details when the request asked for JSON: a numeric
    // `error_code` and an `error_name`) has neither an `error` nor a `code` of the instance's: the
    // instance did not answer, so the outcome is not known. The instance's own answers carry one of
    // them (its claim routes answer `{state: 'error', code}`), and stay refusals.
    if (GATEWAY_STATUS(response.status) && typeof body.error !== 'string' && typeof body.code !== 'string') throw new LostAnswer();
    const code = typeof body.error === 'string' ? body.error : typeof body.code === 'string' ? body.code : `http_${response.status}`;
    throw new DevicesApiError(response.status, code, body);
  }
  return { status: response.status, body: body as T };
}

const get = async <T = Record<string, unknown>>(path: string, headers?: Record<string, string>) =>
  (await call<T>(path, { headers })).body;
/** A read that acts on getting no answer: a poll with its own pauses, or the question whether the way here still stands. */
const getOnce = async <T = Record<string, unknown>>(path: string, headers?: Record<string, string>) =>
  (await call<T>(path, { headers, unanswered: 'fail' })).body;
const post = async <T = Record<string, unknown>>(path: string, body: unknown = {}, signal?: AbortSignal) =>
  (await call<T>(path, { method: 'POST', body, signal })).body;

export type SignOutAnswer = { signedOut: SignedOutDevice[]; healthCleanupPending: boolean };
const signOutAnswer = (body: Record<string, unknown>): SignOutAnswer => ({
  signedOut: (Array.isArray(body.sign_out_results) ? body.sign_out_results : [])
    .map(signedOutFromWire).filter((each): each is SignedOutDevice => each !== null),
  healthCleanupPending: body.health_cleanup_pending === true,
});

export type ClaimForm = { claimId: string; action: string; method: string; fields: Record<string, string>; referrerPolicy: string };
function claimForm(body: Record<string, unknown>): ClaimForm {
  const form = (body.form ?? {}) as Record<string, unknown>;
  const fields = (form.fields ?? {}) as Record<string, unknown>;
  if (typeof body.claim_id !== 'string' || typeof form.action !== 'string') throw new LostAnswer();
  return {
    claimId: body.claim_id,
    action: form.action,
    method: typeof form.method === 'string' ? form.method : 'POST',
    fields: Object.fromEntries(Object.entries(fields).filter((entry): entry is [string, string] => typeof entry[1] === 'string')),
    referrerPolicy: typeof form.referrer_policy === 'string' ? form.referrer_policy : 'strict-origin',
  };
}

export type ClaimState = {
  state: string;
  code?: string;
  reasonCode?: string;
  ownerHint?: string;
  /** Only with `code: 'other_account'`: the account that confirmed the refusal, never the Owner. */
  confirmingEmail?: string;
  hostname?: string;
  disposition?: 'existing' | 'new';
  retryAfterSeconds?: number;
  /** Bound: the account it belongs to, and what else came with the address (`ClaimDone`). */
  email?: string;
  organization?: string;
  shared?: boolean;
  replaces?: string;
  replacesPerhaps?: boolean;
};
const said = (value: unknown) => (typeof value === 'string' && value ? value : undefined);
const claimState = (body: Record<string, unknown>): ClaimState => ({
  state: typeof body.state === 'string' ? body.state : 'unknown',
  code: typeof body.code === 'string' ? body.code : undefined,
  reasonCode: typeof body.reason_code === 'string' ? body.reason_code : undefined,
  ownerHint: typeof body.owner_hint === 'string' ? body.owner_hint : undefined,
  confirmingEmail: typeof body.confirming_account_email === 'string' ? body.confirming_account_email : undefined,
  hostname: typeof body.hostname === 'string' ? body.hostname : undefined,
  disposition: body.binding_disposition === 'existing' || body.binding_disposition === 'new' ? body.binding_disposition : undefined,
  retryAfterSeconds: typeof body.retry_after_seconds === 'number' ? body.retry_after_seconds : undefined,
  email: said((body.account as { email?: unknown } | null | undefined)?.email),
  organization: said(body.organization),
  shared: body.shared === true || undefined,
  replaces: said(body.replaces),
  replacesPerhaps: body.replaces_perhaps === true || undefined,
});

export type RenamePreview = {
  confirmationId: string;
  hostname: string;
  isReturn: boolean;
  holdDays?: number;
  releaseAt?: string;
  healthConnected: boolean;
};

export const devicesApi = {
  /** `once`: whether anybody still answers here is the question itself. */
  status: (once = false) => (once ? getOnce : get)<RemoteAccessStatus>('/api/remote-access/status'),
  start: () => post<RemoteAccessStatus>('/api/remote-access/start'),
  stop: () => post<RemoteAccessStatus>('/api/remote-access/stop'),
  /** Whether `/api/health` reports the saved remote-access binding as damaged (`needs_reentry`), or null if unreadable. */
  remoteCredentialsDamaged: async (): Promise<boolean | null> => {
    const body = await get<Record<string, unknown>>('/api/health');
    const health = body.system_credentials && typeof body.system_credentials === 'object'
      ? body.system_credentials as Record<string, unknown>
      : null;
    if (body.ok !== true || !health) return null;
    return health.remote_access === 'needs_reentry';
  },

  devices: async (language?: string, once = false): Promise<DevicesSnapshot> =>
    devicesFromWire(await (once ? getOnce : get)('/api/devices', language ? { 'Accept-Language': language } : undefined)),
  /** One page of the activity, newest first; `nextCursor` asks for the page of older entries. */
  activity: async (nameOf: (id: string | undefined) => string | null, cursor?: string, limit = 50, once = false): Promise<{ items: DeviceActivity[]; nextCursor: string | null }> => {
    const body = await (once ? getOnce : get)(`/api/devices/activity?limit=${limit}${cursor ? `&cursor=${encodeURIComponent(cursor)}` : ''}`);
    return {
      items: (Array.isArray(body.items) ? body.items : []).map((each) => activityFromWire(each, nameOf))
        .filter((each): each is DeviceActivity => each !== null),
      nextCursor: typeof body.next_cursor === 'string' && body.next_cursor ? body.next_cursor : null,
    };
  },
  /** Who waits for this viewer's answer, for the card on whatever page is open. */
  waiting: async (): Promise<Device[]> => {
    const { body } = await withApiDeadline(GUARD_DEADLINE_MS, undefined, (signal) => call('/api/devices/waiting', { signal, unanswered: 'fail' }));
    return (Array.isArray(body.waiting) ? body.waiting : []).map(waitingFromWire).filter((each): each is Device => each !== null);
  },
  /** How it stands afterwards: somebody else may have answered, or nobody in time. */
  answerWaiting: async (id: string, yes: boolean): Promise<'yes' | 'no' | 'expired' | 'gone'> => {
    const { state } = await withApiDeadline(GUARD_DEADLINE_MS, undefined, (signal) => post(`/api/devices/waiting/${encodeURIComponent(id)}`, { yes }, signal));
    if (state === 'yes' || state === 'no' || state === 'expired' || state === 'gone') return state;
    throw new DevicesApiError(200, 'unknown_answer', {});
  },
  /** Answers how many devices count as confirmed from now. */
  setGuard: async (on: boolean): Promise<number> => {
    const { body } = await withApiDeadline(GUARD_DEADLINE_MS, undefined, (signal) => call('/api/devices/guard', { method: 'PUT', body: { on }, signal }));
    return typeof body.known === 'number' ? body.known : 0;
  },
  /** The owner's passkey for letting in a new device. `askPasskey`: what the browser signs, or at the computer itself where the
   *  browser beside this page is to go for it. `answerPasskey`: whether it counts now. */
  passkey: async (): Promise<PasskeyWay | null> => passkeyFromWire(
    (await withApiDeadline(GUARD_DEADLINE_MS, undefined, (signal) => call('/api/devices/passkeys', { signal, unanswered: 'fail' }))).body),
  askPasskey: async (what: Question['do']): Promise<{ question?: Question; go?: string }> =>
    await withApiDeadline(GUARD_DEADLINE_MS, undefined, (signal) => post('/api/devices/passkeys/ask', { do: what }, signal)) as { question?: Question; go?: string },
  answerPasskey: async (answer: Record<string, unknown>): Promise<boolean> =>
    ['made', 'counts'].includes(String((await withApiDeadline(GUARD_DEADLINE_MS, undefined, (signal) => post('/api/devices/passkeys', { answer }, signal))).state)),
  removePasskey: async (): Promise<void> => {
    await withApiDeadline(GUARD_DEADLINE_MS, undefined, (signal) => call('/api/devices/passkeys', { method: 'DELETE', body: {}, signal }));
  },
  signOut: async (id: string) => signOutAnswer(await post(`/api/devices/${encodeURIComponent(id)}/sign-out`)),
  signOutOthers: async () => signOutAnswer(await post('/api/devices/sign-out-others')),
  setFunction: async (id: string, kind: 'notifications' | 'schedule', on: boolean) => {
    await call(`/api/devices/${encodeURIComponent(id)}/${kind}`, { method: 'PUT', body: { on } });
  },
  /** Restricts an Avibe that is not bound to the computer that runs it, in one step. The page
   *  sends no address: the instance chooses its own loopback and keeps the port. */
  restrictToThisComputer: async () => { await post('/api/devices/host/network-access', { mode: 'this_computer' }); },
  revokeHealth: async (id: string) => { await post(`/api/devices/${encodeURIComponent(id)}/health/revoke`); },
  revokeUnlinkedHealth: async (id: string) => { await post(`/api/devices/unlinked-health/${encodeURIComponent(id)}/revoke`); },
  clearHealth: async () => { await post('/api/devices/health/clear'); },
  clearStorage: async () => { await post('/api/devices/storage/clear'); },

  startClaim: async (locale: string) => claimForm(await post('/api/remote-access/claims', { locale })),
  claim: async (id: string) => claimState(await getOnce(`/api/remote-access/claims/${encodeURIComponent(id)}`)),
  cancelClaim: async (id: string) => { await post(`/api/remote-access/claims/${encodeURIComponent(id)}/cancel`); },

  connection: async (interfaces: TunnelNetworkInterface[]): Promise<ConnectionState | null> =>
    connectionFromWire(await get('/api/devices/connection'), interfaces),
  /**
   * `202`: accepted, not applied; the result is read from the state. `operationId` names the
   * change the instance took on for this setting, when it took one on: how it ended is the
   * outcome that carries the same id.
   */
  changeConnection: async (setting: ConnectionSetting, to: RemoteAccessSettings[keyof RemoteAccessSettings] | boolean): Promise<{ operationId: string | null }> => {
    const { body } = await call('/api/devices/connection', { method: 'PATCH', body: { setting, to } });
    const operation = body.operation && typeof body.operation === 'object' ? body.operation as Record<string, unknown> : {};
    return { operationId: operation.setting === setting && typeof operation.id === 'string' ? operation.id : null };
  },
  interfaces: async (): Promise<TunnelNetworkInterface[]> => {
    const body = await get<{ interfaces?: TunnelNetworkInterface[] }>('/api/remote-access/network-interfaces');
    return Array.isArray(body.interfaces) ? body.interfaces : [];
  },
  /** A refusal (`409`) carries the reason and when to try again: it is an answer, not a failure. */
  optimizeRoute: async (): Promise<RemoteAccessStatus> => {
    try {
      return await post<RemoteAccessStatus>('/api/remote-access/optimize-route');
    } catch (error) {
      if (error instanceof DevicesApiError && error.status === 409) return { ...error.body, ok: false } as RemoteAccessStatus;
      throw error;
    }
  },
  diagnose: () => post<TunnelConnectivityDiagnostics>('/api/remote-access/diagnostics'),

  /** `once`: around a change of the address, where the old one may never answer again. */
  address: async (once = false): Promise<AddressState | null> => addressFromWire(await (once ? getOnce : get)('/api/instance-address')),
  previewRename: async (prefix: string): Promise<RenamePreview> => {
    const body = await post('/api/instance-address/preview', { prefix });
    if (typeof body.confirmation_id !== 'string' || typeof body.hostname !== 'string') throw new LostAnswer();
    return {
      confirmationId: body.confirmation_id,
      hostname: body.hostname,
      isReturn: body.is_return === true,
      holdDays: typeof body.hold_days === 'number' ? body.hold_days : undefined,
      releaseAt: typeof body.release_at_if_changed_now === 'string' ? body.release_at_if_changed_now : undefined,
      healthConnected: body.health_connected === true,
    };
  },
  /** `applied` with the new address, or `pending`: the page then polls the address state. */
  changeAddress: async (confirmationId: string): Promise<{ state: 'applied'; hostname: string; publicUrl: string } | { state: 'pending' }> => {
    const body = await post('/api/instance-address/change', { confirmation_id: confirmationId });
    return body.state === 'applied' && typeof body.hostname === 'string' && typeof body.public_url === 'string'
      ? { state: 'applied', hostname: body.hostname, publicUrl: body.public_url }
      : { state: 'pending' };
  },

  rebind: async (): Promise<RebindState> => rebindFromWire(await get('/api/remote-access/rebind')),
  /**
   * Whether this instance has binding again at all (a build before it answers 404). True only on
   * the instance's own word, an overview or one of its refusals; no such route, an answer that is
   * not its JSON, or no answer, is not that word, so nothing is said that points there.
   */
  rebindOffered: async (): Promise<boolean> => {
    try {
      await getOnce('/api/remote-access/rebind');
      return true;
    } catch (error) {
      // Only the overview's own refusals: the role gate answers a member before any route is
      // looked up, and the tunnel answers for an instance it cannot reach.
      return error instanceof DevicesApiError && rebindUnavailable(error.code) !== null;
    }
  },
  startRebind: async (locale: string) => claimForm(await post('/api/remote-access/rebind/claims', { locale })),
  rebindClaim: async (id: string) => claimState(await getOnce(`/api/remote-access/rebind/claims/${encodeURIComponent(id)}`)),
  cancelRebind: async (id: string) => { await post(`/api/remote-access/rebind/claims/${encodeURIComponent(id)}/cancel`); },
  /**
   * Binding as a new computer, previewed. `unbind`: the binding at avibe.bot is deleted first.
   * `localAfterRefusal`: after avibe.bot refused that because this computer's key no longer works,
   * clear this computer only. (The older local-only reset answers `reload_required` now.)
   */
  previewReset: async (id: string, action: ResetAction, signal?: AbortSignal): Promise<{ confirmationId: string; healthConnected: boolean }> => {
    const body = await postWithDeadline(`/api/remote-access/rebind/claims/${encodeURIComponent(id)}/reset${resetPath[action]}/preview`, signal);
    if (typeof body.confirmation_id !== 'string') throw new LostAnswer();
    return { confirmationId: body.confirmation_id, healthConnected: body.health_connected === true };
  },
  /** `unpaired` only when the reset finished; `resetting` when Avibe carries on with it;
   *  `unbinding` when it is deleting the binding at avibe.bot first. */
  reset: async (id: string, confirmationId: string, action: ResetAction): Promise<'unpaired' | 'resetting' | 'unbinding'> => {
    const body = await post(`/api/remote-access/rebind/claims/${encodeURIComponent(id)}/reset${resetPath[action]}`, { confirmation_id: confirmationId });
    return body.state === 'unpaired' ? 'unpaired' : body.state === 'unbinding' ? 'unbinding' : 'resetting';
  },

  /** Local-only reset when sealed remote credentials are damaged or missing (`needs_reentry`). */
  previewDamagedReset: async (): Promise<{ confirmationId: string; hasSyncedHealthData: boolean }> => {
    const body = await post('/api/remote-access/rebind/damaged-reset/preview', {});
    if (typeof body.confirmation_id !== 'string') throw new LostAnswer();
    return {
      confirmationId: body.confirmation_id,
      hasSyncedHealthData: body.has_synced_health_data === true,
    };
  },
  damagedReset: async (confirmationId: string): Promise<'unpaired' | 'resetting'> => {
    const body = await post('/api/remote-access/rebind/damaged-reset', { confirmation_id: confirmationId });
    return body.state === 'unpaired' ? 'unpaired' : 'resetting';
  },

  /** Sign-in recovery for a damaged binding (`needs_reentry` with `can_sign_in: true`). */
  startDamagedSignIn: async (locale: string): Promise<{ claimId: string; userUrl: string; expiresAt?: string }> => {
    const body = await post('/api/remote-access/rebind/sign-in', { locale });
    if (typeof body.claim_id !== 'string' || typeof body.user_url !== 'string') throw new LostAnswer();
    return {
      claimId: body.claim_id,
      userUrl: body.user_url,
      expiresAt: typeof body.expires_at === 'string' ? body.expires_at : undefined,
    };
  },
  damagedSignInState: async (claimId: string): Promise<SignInAttempt> => {
    const body = await getOnce(`/api/remote-access/rebind/sign-in/${encodeURIComponent(claimId)}`);
    const parsed = signInAttemptFromWire(body, claimId);
    if (!parsed) throw new LostAnswer();
    return parsed;
  },
  cancelDamagedSignIn: async (claimId: string): Promise<void> => {
    await post(`/api/remote-access/rebind/sign-in/${encodeURIComponent(claimId)}/cancel`, {});
  },

  /** 「解除绑定」: a single-use confirmation, then the instance takes it over (202). */
  unbindPreview: async (signal?: AbortSignal): Promise<string> => {
    const body = await postWithDeadline('/api/remote-access/unbind/preview', signal);
    if (typeof body.confirmation_id !== 'string') throw new LostAnswer();
    return body.confirmation_id;
  },
  unbindCommit: async (confirmationId: string): Promise<void> => {
    await post('/api/remote-access/unbind/commit', { confirmation_id: confirmationId });
  },
};

export type DevicesApi = typeof devicesApi;
export type ResetAction = 'unbind' | 'localAfterRefusal';
const resetPath = { unbind: '/unbind', localAfterRefusal: '/local-after-refusal' } as const satisfies Record<ResetAction, string>;
export type { DeviceFunction };
