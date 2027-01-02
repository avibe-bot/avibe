import { hasDesktopNativeVoiceCapture } from './desktopShell';
import { desktopVoiceBridge, desktopVoiceStop } from './desktopVoiceCapture';
import { expectReturnAnswer, holdPageRequests, holdPageWrites, pageCanHoldWrites } from './pageConnections';
import { notePageHold } from './pageReport';

export type NativePlatform = 'ios' | 'android';
export type NativeCapability =
  | 'accountPresentation'
  | 'appLock'
  | 'app'
  | 'badge'
  | 'device'
  | 'deviceHealthApproval'
  | 'deviceLink'
  | 'deviceOpenRequest'
  | 'health'
  | 'haptics'
  | 'instancePresentation'
  | 'keyboardResizesViewport'
  | 'localNotificationSettings'
  | 'localNotifications'
  | 'lockScreenProgress'
  | 'network'
  | 'notifications'
  | 'pageDiagnostics'
  | 'push'
  | 'showHomeScreen'
  | 'systemSchedule'
  | 'turnObservation'
  | 'viewport'
  | 'voice'
  | 'voicePermissionRequest'
  | 'voiceCapture'
  | 'voiceHold';
export type NativeImpactStyle = 'light' | 'medium' | 'heavy' | 'soft' | 'rigid';
export type NativeNotificationType = 'success' | 'warning' | 'error';
export type NativeVoicePermission = 'granted' | 'denied' | 'prompt';
export type NativePushSubscription = {
  endpoint: string;
  keys: { p256dh: string; auth: string };
};
export type NativePushRevokeState = 'active' | 'absent' | 'pending';
/** iOS's notification permission for the App. Older shells don't say. */
export type NativePushPermission = 'granted' | 'notDetermined' | 'denied';
export type NativeLocalNotificationStatus = {
  state: 'on' | 'off';
  permission: NativePushPermission;
  googleServices?: boolean;
  /** True only for missing/invalid services, not a temporary availability failure. */
  googleServicesMissing?: boolean;
  pushOptInRequired?: boolean;
  /** Device-owned, once-only Android 12-or-earlier home invitation. */
  pushSetupRequired?: boolean;
  /** Current Workbench scope; null once background delivery is ready. */
  pushFailure?: 'google_unreachable' | 'unavailable' | null;
};
export type NativeLocalNotificationTestResult = NativeLocalNotificationStatus & {
  posted: boolean;
};
export type NativePushStatus =
  | {
      state: 'unavailable' | 'off';
      revokeState?: NativePushRevokeState;
      endpoint?: string;
      permission?: NativePushPermission;
    }
  | ({
      state: 'on';
      revokeState?: NativePushRevokeState;
      permission?: NativePushPermission;
    } & NativePushSubscription);

export type NativeDirectPreference = 'tunnel' | 'direct';
/**
 * `direct.status()` and `direct.transportChanged`, as specified in
 * docs/plans/ios-app.md section 4. `preferred` is what this document's new
 * connections try first, ordered by `sequence`. `closure` counts the times the
 * shell closed connections for this host because their path was lost; it only
 * grows, and each increase asks the Web UI to reconnect once.
 */
export type NativeDirectStatus = {
  preferred: NativeDirectPreference;
  sequence: number;
  closure: number;
  /** `direct` version 3: the kind of path the shell's own direct connection
   *  runs on while `preferred` is `direct`; null when not known. */
  path: NativeDirectPathKind | null;
  /** `direct` version 4: the shell's direct path carries reads while
   *  confirmation over the public name is still owed. */
  yesOwed?: boolean;
};

/** The kind of path the App's own direct connection runs on. */
export type NativeDirectPathKind = 'relay' | 'ipv4' | 'ipv6';

export type NativeBridgeError = {
  code: string;
  message: string;
};

export type NativeAppInfo = {
  contract: 1;
  platform: NativePlatform;
  shellVersion: string;
  capabilities: Record<string, number>;
  /** With `instancePresentation`: the selected instance's identity and display name. */
  instance?: { id?: string; name?: string };
  /** With `systemSchedule`: the stable identity of this App installation. */
  device?: { id?: string };
};

/**
 * `device.describe`: who this iPhone or computer is, as the page reports it to
 * the instance's device list (`POST /api/devices/self`). Display and grouping
 * only. `installation_id` is derived per instance by the App.
 */
export type NativeDeviceDescription = {
  kind: 'iphone_app' | 'desktop_app';
  display_name: string;
  installation_id?: string;
  aliases: Array<{ source: 'health' | 'schedule'; id: string }>;
  app_version: string;
  system_version: string;
};

export type NativeSystemScheduleRequest = {
  requestId: string;
  operationId: string;
  kind: 'alarm' | 'reminder';
  title: string;
  fireAt: string;
  timeZone: string;
  recurrence: null;
  instanceId: string;
  sessionId: string;
  expiresAt: string;
};

export type NativeSystemScheduleCancel = Pick<
  NativeSystemScheduleRequest,
  'requestId' | 'operationId' | 'kind'
> & {
  purpose: 'user';
};

export type NativeSystemScheduleReceipt = {
  contract: 1;
  requestId: string;
  operationId: string;
  kind: 'alarm' | 'reminder';
  state:
    | 'scheduled'
    | 'user_denied'
    | 'permission_denied'
    | 'unsupported'
    | 'failed'
    | 'expired'
    | 'stale_context'
    | 'cancelled';
  systemIdentifier: string | null;
  fireAt: string | null;
  timeZone: string | null;
  authorization: 'not_determined' | 'authorized' | 'denied' | 'restricted' | 'unsupported';
  error: { code: string; message: string } | null;
};

export interface AvibeNative {
  readonly contract: 1;
  /** `desktop`: the desktop app, in a window of another computer's instance.
   *  It answers `direct` only, and is not a native shell in any other sense.
   *  `macos`: the macOS desktop voice capture bridge only (never `isNativeShell()`). */
  readonly platform: NativePlatform | 'desktop' | 'macos';
  readonly shellVersion: string;
  readonly capabilities: Readonly<Record<string, number>>;
  call<T>(method: string, params?: Record<string, unknown>): Promise<T>;
  on(event: string, handler: (payload: unknown) => void): () => void;
}

export type AvibeDeviceHealthApprovalResult =
  | { approval: string; expires_at: string }
  | { error: 'source_changed' }
  | null;

export interface AvibeDevicePageApi {
  readonly healthApproval: (
    params: unknown,
  ) => Promise<AvibeDeviceHealthApprovalResult>;
}

declare global {
  interface Window {
    /** Defined at document start by an Avibe native shell for a trusted main frame. */
    readonly avibeNative?: AvibeNative;
    /** The Android compatibility recorder, installed on a committed Workbench document. */
    readonly avibeAndroidVoice?: AvibeNative;
    /** Installed only on a confirmed device channel v1 primary Workbench with deviceHealthApproval === 1. */
    readonly avibeDevice?: AvibeDevicePageApi;
  }
}

function bridgeOn(platforms: readonly string[]): AvibeNative | null {
  if (typeof window === 'undefined') return null;
  const candidate = window.avibeNative;
  if (
    candidate?.contract !== 1
    || !platforms.includes(candidate.platform)
    || typeof candidate.call !== 'function'
    || typeof candidate.on !== 'function'
    || !candidate.capabilities
  ) {
    return null;
  }
  return candidate;
}

const PHONE_PLATFORMS: readonly NativePlatform[] = ['ios', 'android'];

/** The phone App's bridge. Everything that means "inside the App" asks this. */
function bridge(): AvibeNative | null {
  return bridgeOn(PHONE_PLATFORMS);
}

export function isAndroidNativeShell(): boolean {
  return bridge()?.platform === 'android' || isAndroidCompatibility();
}

export function isAndroidCompatibility(): boolean {
  return typeof navigator !== 'undefined' && /\bAvibeAndroidCompat\/1\b/.test(navigator.userAgent);
}

export const ANDROID_COMPAT_BRIDGE_READY = 'avibe:android-compat-bridge-ready';

function androidCompatibilityBridge(): AvibeNative | null {
  if (!isAndroidCompatibility() || typeof window === 'undefined') return null;
  const native = window.avibeAndroidVoice;
  return native?.contract === 1 && native.platform === 'android' &&
    typeof native.call === 'function' && typeof native.on === 'function' &&
    native.capabilities && typeof native.capabilities === 'object' ? native : null;
}

/** Probe now and again when the compatibility document receives its bridge. */
export function watchNativeCompatibilityReady(probe: () => void): (() => void) | undefined {
  if (!isAndroidCompatibility() || typeof window === 'undefined') {
    probe();
    return;
  }
  window.addEventListener(ANDROID_COMPAT_BRIDGE_READY, probe);
  probe();
  return () => window.removeEventListener(ANDROID_COMPAT_BRIDGE_READY, probe);
}

/** Acknowledged route for new requests after a foreground Android network handover. */
export function onAndroidWorkbenchRouteReady(handler: (direct: boolean) => void): () => void {
  let subscribed: AvibeNative | null = null;
  let unsubscribe: (() => void) | undefined;
  let lastGeneration = 0;
  const stopWatching = watchNativeCompatibilityReady(() => {
    const native = bridgeOn(['android']) ?? androidCompatibilityBridge();
    if (!native || native === subscribed) return;
    unsubscribe?.();
    subscribed = native;
    unsubscribe = native.on('android.workbenchRouteReady', (payload) => {
      if (typeof payload !== 'object' || payload === null) return;
      const { generation, direct } = payload as { generation?: unknown; direct?: unknown };
      if (typeof generation !== 'number' || !Number.isSafeInteger(generation) || generation <= lastGeneration ||
          typeof direct !== 'boolean') return;
      lastGeneration = generation;
      handler(direct);
    });
  });
  return () => {
    stopWatching?.();
    unsubscribe?.();
  };
}

function voiceBridge(): AvibeNative | null {
  return bridge() ?? androidCompatibilityBridge() ?? desktopVoiceBridge();
}

async function callNativeVoice<T>(
  capability: 'voice' | 'voiceCapture',
  method: string,
  params: Record<string, unknown> = {},
): Promise<T | null> {
  const native = voiceBridge();
  if (!native || (native.capabilities[capability] ?? 0) < 1) return null;
  return native.call<T>(method, params);
}

export function isNativeShell(): boolean {
  return bridge() !== null;
}

function bridgeForCapability(capability: string): AvibeNative | null {
  if (capability === 'accountPresentation' || capability === 'instancePresentation' ||
      capability === 'push' || capability === 'notifications') {
    return bridge() ?? androidCompatibilityBridge();
  }
  return bridge();
}

export function hasNativeCapability(
  capability: string,
  minimumVersion = 1,
): boolean {
  const native = bridgeForCapability(capability);
  return Boolean(native && (native.capabilities[capability] ?? 0) >= minimumVersion);
}

async function callNative<T>(
  capability: NativeCapability,
  method: string,
  params: Record<string, unknown> = {},
): Promise<T | null> {
  const native = bridgeForCapability(capability);
  if (!native || (native.capabilities[capability] ?? 0) < 1) return null;
  return native.call<T>(method, params);
}

/** The capability a shell advertises when it can present the system share sheet for a Show. */
export const NATIVE_SHARE_CAPABILITY = 'c1.share_draft';
export type NativeShareKind = 'link' | 'pdf' | 'image';
export type NativeShareStatus = 'completed' | 'cancelled' | 'failed' | 'expired';
/**
 * The terminal outcome of one `share.present`. `completed` means only that the system sheet
 * reported a successful handoff. A refusal the Web UI decides on its own (no capability, a probe
 * that does not offer the kind) reads as `failed` with `capability_mismatch`.
 */
export type NativeShareResult = {
  operationId: string;
  kind: NativeShareKind;
  status: NativeShareStatus;
  error?: { code: string };
};

const NATIVE_SHARE_STATUSES: readonly NativeShareStatus[] = ['completed', 'cancelled', 'failed', 'expired'];
const NATIVE_SHARE_MAX_SESSION_ID_LENGTH = 200;

type ShareShell = { call<T>(method: string, params?: Record<string, unknown>): Promise<T> };

function phoneShare(): ShareShell | null {
  const native = bridge();
  return native && (native.capabilities[NATIVE_SHARE_CAPABILITY] ?? 0) >= 1 ? native : null;
}

/**
 * The desktop app marks a window that can share its Show: a display capability, checked again
 * natively. The Workbench carries the shell marker; a native Show window carries the app-window
 * marker instead (`app_windows.rs`), never the shell's.
 */
function desktopShareMarked(): boolean {
  return typeof window !== 'undefined'
    && (window.__AVIBE_DESKTOP_SHELL__ === true || window.__AVIBE_NATIVE_APP_WINDOW__ === true)
    && window.__AVIBE_DESKTOP_SHOW_SHARE__ === 1;
}

/**
 * Who answers `share.capabilities` and `share.present`: the phone app's bridge, or the macOS
 * desktop app's one share command, which takes the same requests and gives the same answers.
 */
function shareShell(): ShareShell | null {
  const native = phoneShare();
  if (native) return native;
  if (!desktopShareMarked()) return null;
  const internals = (window as unknown as {
    __TAURI_INTERNALS__?: { invoke?: (command: string, args?: Record<string, unknown>) => Promise<unknown> };
  }).__TAURI_INTERNALS__;
  const invoke = internals?.invoke?.bind(internals);
  if (!invoke) return null;
  return {
    call: async <T>(method: string, params: Record<string, unknown> = {}) =>
      (await invoke('desktop_show_share', { request: { ...params, method } })) as T,
  };
}

/** Whether this shell can share a Show through `share.present` (any kind). */
export function hasNativeShare(): boolean {
  return phoneShare() !== null || desktopShareMarked();
}

/**
 * Whether this shell can also export the Show as a PDF or image: the phone app (which says
 * which kinds when asked), or a desktop Show window. The desktop Workbench shares links only.
 */
export function hasNativeShareExport(): boolean {
  if (phoneShare() !== null) return true;
  return desktopShareMarked() && window.__AVIBE_DESKTOP_SHOW_EXPORT__ === 1;
}

function newShareOperationId(): string | null {
  const crypto = globalThis.crypto;
  if (typeof crypto?.randomUUID === 'function') return crypto.randomUUID();
  if (typeof crypto?.getRandomValues !== 'function') return null;
  const bytes = crypto.getRandomValues(new Uint8Array(16));
  bytes[6] = (bytes[6] & 0x0f) | 0x40;
  bytes[8] = (bytes[8] & 0x3f) | 0x80;
  const hex = Array.from(bytes, (byte) => byte.toString(16).padStart(2, '0')).join('');
  return `${hex.slice(0, 8)}-${hex.slice(8, 12)}-${hex.slice(12, 16)}-${hex.slice(16, 20)}-${hex.slice(20)}`;
}

function offersShareKind(capabilities: unknown, kind: NativeShareKind): boolean {
  if (!capabilities || typeof capabilities !== 'object') return false;
  const { version, outbound_kinds: outbound } = capabilities as {
    version?: unknown;
    outbound_kinds?: unknown;
  };
  return version === 1 && Array.isArray(outbound) && outbound.includes(kind);
}

function bridgeErrorCode(error: unknown, fallback: string): string {
  if (error && typeof error === 'object' && 'code' in error) {
    const { code } = error as { code?: unknown };
    if (typeof code === 'string' && code) return code;
  }
  return fallback;
}

/**
 * Asks the shell to share the Show of `sessionId` as its link, or as a PDF or image of the part of
 * its page the user sees now. The call names only the kind and the Session: the shell reads the link
 * and title from this instance's own Show APIs and captures the visible frame itself, so no URL,
 * title, geometry, or content crosses the bridge, and no permission changes. For `pdf` and `image`
 * the caller must have removed every overlay above the page first. Never throws.
 */
export async function nativeSharePresent(
  kind: NativeShareKind,
  sessionId: string,
): Promise<NativeShareResult> {
  const operationId = newShareOperationId() ?? '';
  const failed = (code: string): NativeShareResult => ({
    operationId,
    kind,
    status: 'failed',
    error: { code },
  });
  if (!hasNativeShare()) return failed('capability_mismatch');
  const native = shareShell();
  if (!native || !operationId) return failed('unavailable');
  if (!sessionId || sessionId.length > NATIVE_SHARE_MAX_SESSION_ID_LENGTH) {
    return failed('invalid_request');
  }
  try {
    const capabilities = await native.call<unknown>('share.capabilities');
    if (!offersShareKind(capabilities, kind)) return failed('capability_mismatch');
  } catch (error) {
    return failed(bridgeErrorCode(error, 'unavailable'));
  }
  let result: unknown;
  try {
    result = await native.call<unknown>('share.present', { operationId, kind, sessionId });
  } catch (error) {
    return failed(bridgeErrorCode(error, 'unavailable'));
  }
  if (!result || typeof result !== 'object') return failed('invalid_response');
  const { operationId: echoedId, kind: echoedKind, status, error } = result as {
    operationId?: unknown;
    kind?: unknown;
    status?: unknown;
    error?: unknown;
  };
  if (
    echoedId !== operationId
    || echoedKind !== kind
    || !NATIVE_SHARE_STATUSES.includes(status as NativeShareStatus)
  ) {
    return failed('invalid_response');
  }
  const shareStatus = status as NativeShareStatus;
  if (shareStatus === 'failed' || shareStatus === 'expired') {
    return {
      operationId,
      kind,
      status: shareStatus,
      error: { code: bridgeErrorCode(error, shareStatus) },
    };
  }
  return { operationId, kind, status: shareStatus };
}

export async function nativeInstancePresentationInfo(): Promise<NativeAppInfo | null> {
  return callNative<NativeAppInfo>('instancePresentation', 'app.info');
}

export async function nativeAppInfo(): Promise<NativeAppInfo | null> {
  return callNative<NativeAppInfo>('app', 'app.info');
}

export async function nativeDeviceDescribe(params: { health_binding?: true } = {}): Promise<unknown> {
  return callNative<unknown>('device', 'device.describe', params);
}

function isPrimaryTopFrame(): boolean {
  if (typeof window === 'undefined') return false;
  try {
    return window.self === window.top;
  } catch {
    return false;
  }
}

function iosDeviceLinkBridge(): AvibeNative | null {
  if (!isPrimaryTopFrame()) return null;
  const native = bridgeOn(['ios']);
  if (!native || native.capabilities.deviceLink !== 1) return null;
  return native;
}

/** True only in a top-frame iOS shell advertising exact numeric `capabilities.deviceLink === 1`. */
export function hasNativeDeviceLinkV1(): boolean {
  return iosDeviceLinkBridge() !== null;
}

/** True only when `hasNativeDeviceLinkV1()` and exact numeric `capabilities.deviceHealthApproval === 1`. */
export function hasNativeDeviceHealthApprovalV1(): boolean {
  const native = iosDeviceLinkBridge();
  return native !== null && native.capabilities.deviceHealthApproval === 1;
}

/** Device channel v1: asks the iOS shell for the current link state or a fresh challenge. */
export async function nativeDeviceLinkChallenge(): Promise<unknown> {
  const native = iosDeviceLinkBridge();
  if (!native) return null;
  return native.call<unknown>('device.linkChallenge', {});
}

/** Closed reason alphabet returned by `device.openRequest` when `opened` is false. */
export type NativeDeviceOpenRequestReason =
  | 'busy'
  | 'covered'
  | 'not_pending'
  | 'link_unavailable'
  | 'retry_later';

export type NativeDeviceOpenRequestResult = {
  opened: boolean;
  reason?: NativeDeviceOpenRequestReason;
};

const NATIVE_DEVICE_OPEN_REQUEST_REASONS = new Set<string>([
  'busy',
  'covered',
  'not_pending',
  'link_unavailable',
  'retry_later',
]);

/** Device channel v1: asks the iOS shell to open the native confirmation sheet for a pending request. */
export async function nativeDeviceOpenRequest(
  requestId: string,
): Promise<NativeDeviceOpenRequestResult | null> {
  try {
    const res = await callNative<{ opened?: unknown; reason?: unknown }>(
      'deviceOpenRequest',
      'device.openRequest',
      { requestId },
    );
    if (!res) return null;
    if (res.opened === true) return { opened: true };
    const reason =
      typeof res.reason === 'string' && NATIVE_DEVICE_OPEN_REQUEST_REASONS.has(res.reason)
        ? (res.reason as NativeDeviceOpenRequestReason)
        : undefined;
    return reason ? { opened: false, reason } : { opened: false };
  } catch {
    return null;
  }
}

/** Device channel v1: hands the instance-issued code back to the iOS shell for the matching attempt. */
export async function nativeDeviceLinkRedeem(params: {
  attempt: string;
  code: string;
}): Promise<unknown> {
  const native = iosDeviceLinkBridge();
  if (!native) return null;
  return native.call<unknown>('device.linkRedeem', {
    attempt: params.attempt,
    code: params.code,
  });
}

/** Announces that the Desktop app has given this document its description (below). */
export const DESKTOP_DEVICE_EVENT = 'avibe:desktop-device';

/**
 * The Desktop app's `device.describe`, given to the Workbench document of its committed view of
 * another computer's instance when the view is published or the document loads
 * (desktop/src-tauri/src/device_description.rs); undefined anywhere else, and until then. Unchecked.
 */
export function desktopDeviceDescription(): unknown {
  if (typeof window === 'undefined') return undefined;
  return (window as unknown as { __AVIBE_DESKTOP_DEVICE__?: unknown }).__AVIBE_DESKTOP_DEVICE__;
}

/** Establishes a connection only; request completion comes from the instance API. */
export async function nativeHealthConnect(params: { requestId: string; pairingCode: string; supportedMetrics?: string[]; requestedMetrics?: string[]; expansion?: boolean }): Promise<{ state: 'connected' | 'declined' | 'failed' } | null> {
  return callNative('health', 'health.connect', params);
}

/** Kinds supported for NEW schedules; recovery/cancel retain device ownership. */
export async function nativeSystemScheduleKinds(): Promise<Array<'alarm' | 'reminder'>> {
  // Unknown capabilities prohibit NEW creates, while device-bound recovery and
  // cancellation still reach Runtime with an empty kinds list.
  const result = await callNative<{ contract: number; supportedKinds: unknown }>(
    'systemSchedule', 'systemSchedule.capabilities',
  ).catch(() => null);
  const kinds = result?.supportedKinds;
  if (result?.contract !== 1 || !Array.isArray(kinds)
    || kinds.some((kind) => kind !== 'alarm' && kind !== 'reminder')) return [];
  return [...new Set(kinds)] as Array<'alarm' | 'reminder'>;
}

export async function nativeSystemScheduleRequest(
  request: NativeSystemScheduleRequest,
): Promise<NativeSystemScheduleReceipt | null> {
  return callNative<NativeSystemScheduleReceipt>(
    'systemSchedule',
    'systemSchedule.request',
    request,
  );
}

export async function nativeSystemScheduleCancel(
  request: NativeSystemScheduleCancel,
): Promise<NativeSystemScheduleReceipt | null> {
  return callNative<NativeSystemScheduleReceipt>(
    'systemSchedule',
    'systemSchedule.cancel',
    request,
  );
}

export function hasNativeShowHomeScreen(): boolean {
  return bridge()?.platform === 'ios' && hasNativeCapability('showHomeScreen');
}

export async function openNativeExternal(url: string): Promise<boolean> {
  try {
    const result = await callNative<{ opened: boolean }>(
      'app',
      'app.openExternal',
      { url },
    );
    return result?.opened === true;
  } catch {
    return false;
  }
}

/**
 * Every in-App account entry (the header avatar, More's account, the account menu). Where the
 * header names the instance (`instancePresentation`), the shell's sheet opens on the Account page
 * (`#sheet-account`) and the name opens the instances; older shells open their account sheet as
 * before. False where the shell lacks account presentation or the call fails, for instance on a
 * second tap while the account already covers the page: never take that for a wish to sign out.
 */
export async function nativeShowAccount(): Promise<boolean> {
  try {
    if (!hasNativeCapability('accountPresentation')) return false;
    await callNative<null>(
      'accountPresentation',
      'app.showAccount',
      hasNativeCapability('instancePresentation') ? { start: 'account' } : {},
    );
    return true;
  } catch {
    return false;
  }
}

/**
 * Opens the shell's instances sheet over this page (`instancePresentation`): the instance list
 * without the account. False where the shell lacks the capability or the call fails.
 */
export async function nativeShowInstances(): Promise<boolean> {
  try {
    if (!hasNativeCapability('instancePresentation')) return false;
    await callNative<null>('instancePresentation', 'app.showInstances');
    return true;
  } catch {
    return false;
  }
}

export async function setNativeAccountActionAvailable(
  available: boolean,
): Promise<boolean> {
  try {
    if (!hasNativeCapability('accountPresentation', 2)) return false;
    await callNative<null>(
      'accountPresentation',
      'app.setAccountActionAvailable',
      { available },
    );
    return true;
  } catch {
    return false;
  }
}

/**
 * Sets the native App's icon badge to `count`, the Inbox total; 0 clears it.
 * Fire-and-forget: true when the shell has the `badge` capability and the call
 * went out, false where the shell predates it (or there is no shell), which
 * leaves the badge to whatever else sets it.
 */
export function setNativeBadge(count: number): boolean {
  if (!hasNativeCapability('badge')) return false;
  const value = Number.isFinite(count) ? Math.max(0, Math.floor(count)) : 0;
  void callNative<null>('badge', 'badge.set', { count: value }).catch(() => {});
  return true;
}

function androidLocalNotifications(minimumVersion = 1): AvibeNative | null {
  const native = bridge() ?? androidCompatibilityBridge();
  return native?.platform === 'android'
    && (native.capabilities.localNotifications ?? 0) >= minimumVersion
    ? native
    : null;
}

// Base64 expands 9,000 bytes to 12,000 characters, leaving room for the
// envelope and the compatibility document key within Android's 16,384 limit.
const DOCUMENT_SAVE_CHUNK_BYTES = 9_000;
const DOCUMENT_SAVE_MAX_BYTES = 4 * 1024 * 1024;

export type GeneratedDocumentSave = 'picker_opened' | 'too_large' | 'failed' | 'cancelled';

/**
 * Save a locally generated file through Android's system picker. A null return
 * leaves the caller's existing synchronous browser download gesture intact.
 * A resolved picker_opened only acknowledges the handoff, not the file write.
 */
export function saveNativeGeneratedDocument(
  blob: Blob,
  filename: string,
  signal: AbortSignal,
): Promise<GeneratedDocumentSave> | null {
  const native = bridge() ?? androidCompatibilityBridge();
  if (native?.platform !== 'android' || native.capabilities.documentSave !== 1) return null;
  if (blob.size > DOCUMENT_SAVE_MAX_BYTES) return Promise.resolve('too_large');
  if (signal.aborted) return Promise.resolve('cancelled');

  return (async () => {
    const transfer = Array.from(crypto.getRandomValues(new Uint8Array(16)),
      byte => byte.toString(16).padStart(2, '0')).join('');
    let pickerOpened = false;
    let cancelSent = false;
    const cancel = () => {
      if (cancelSent) return;
      cancelSent = true;
      void native.call('documentSave.cancel', { transfer }).catch(() => {});
    };
    signal.addEventListener('abort', cancel, { once: true });
    try {
      await native.call('documentSave.begin', {
        transfer, filename, mime: blob.type.split(';')[0] || 'application/octet-stream', size: blob.size,
      });
      for (let offset = 0; offset < blob.size; offset += DOCUMENT_SAVE_CHUNK_BYTES) {
        if (signal.aborted) return 'cancelled';
        const chunk = new Uint8Array(await blob.slice(offset, offset + DOCUMENT_SAVE_CHUNK_BYTES).arrayBuffer());
        if (signal.aborted) return 'cancelled';
        const base64 = btoa(String.fromCharCode(...chunk));
        await native.call('documentSave.append', { transfer, offset, base64 });
      }
      if (signal.aborted) return 'cancelled';
      await native.call('documentSave.finish', { transfer });
      if (signal.aborted) return 'cancelled';
      pickerOpened = true;
      return 'picker_opened';
    } catch {
      return signal.aborted ? 'cancelled' : 'failed';
    } finally {
      signal.removeEventListener('abort', cancel);
      if (!pickerOpened) cancel();
    }
  })();
}

export function hasAndroidLocalNotifications(): boolean {
  return androidLocalNotifications() !== null;
}

/** Whether this Android shell owns the device-notification settings row. */
export function hasAndroidNotificationSettings(): boolean {
  const native = bridge() ?? androidCompatibilityBridge();
  return native?.platform === 'android'
    && (native.capabilities.localNotificationSettings ?? 0) >= 1;
}

/** The compatibility WebView announces its bridge after the document commits. */
export function areAndroidNotificationSettingsPending(): boolean {
  return isAndroidCompatibility() && androidCompatibilityBridge() === null;
}

async function callAndroidNotificationSettings(
  method: string,
  params: Record<string, unknown> = {},
): Promise<NativeLocalNotificationStatus | null> {
  const native = bridge() ?? androidCompatibilityBridge();
  if (
    native?.platform !== 'android'
    || (native.capabilities.localNotificationSettings ?? 0) < 1
  ) return null;
  const result = await native.call<NativeLocalNotificationStatus>(method, params);
  if (
    !result
    || (result.state !== 'on' && result.state !== 'off')
    || !['granted', 'notDetermined', 'denied'].includes(result.permission)
  ) {
    throw new Error('invalid_local_notification_status');
  }
  return result;
}

export function nativeLocalNotificationStatus(): Promise<NativeLocalNotificationStatus | null> {
  return callAndroidNotificationSettings('localNotifications.status');
}

export function enableNativeLocalNotifications(): Promise<NativeLocalNotificationStatus | null> {
  return callAndroidNotificationSettings('localNotifications.enable');
}

export function testNativeLocalNotifications(): Promise<NativeLocalNotificationTestResult | null> {
  return callAndroidNotificationSettings('localNotifications.test')
    .then((result) => {
      if (result === null) return null;
      const posted = (result as NativeLocalNotificationTestResult).posted;
      if (typeof posted !== 'boolean') throw new Error('invalid_local_notification_test_result');
      return { ...result, posted };
    });
}

export function disableNativeLocalNotifications(): Promise<NativeLocalNotificationStatus | null> {
  return callAndroidNotificationSettings('localNotifications.disable');
}

export function dismissNativeNotificationSetup(): Promise<NativeLocalNotificationStatus | null> {
  return callAndroidNotificationSettings('localNotifications.dismissSetup');
}

/** Status changes are observation only: subscribing here would loop after push.confirm. */
export function onNativeLocalNotificationsChanged(handler: () => void): () => void {
  let stop: (() => void) | undefined;
  const watch = watchNativeCompatibilityReady(() => {
    const native = bridge() ?? androidCompatibilityBridge();
    if (stop || native?.platform !== 'android'
      || (native.capabilities.localNotificationSettings ?? 0) < 1) return;
    stop = native.on('localNotifications.changed', handler);
  });
  return () => { watch?.(); stop?.(); };
}

/** The authoritative unread counts for conversations with notifications enabled. */
export function syncAndroidLocalNotifications(counts: Record<string, number>): void {
  const native = androidLocalNotifications();
  if (!native) return;
  // Keep the full snapshot within the Android bridge limit. Truncating it
  // would tell Android that the omitted conversations were read.
  const payload = { counts };
  if (JSON.stringify(payload).length > 15_000) return;
  void native.call('notifications.unread', payload).catch(() => {});
}

/** The most unread Sessions one `notifications.reconcile` may name (docs/plans/ios-app.md section 4). */
export const NATIVE_RECONCILE_MAX_SESSIONS = 1000;
const NATIVE_RECONCILE_MAX_ID_LENGTH = 200;

/**
 * Tells the native App which Sessions are unread in a whole unread map the
 * server returned, so it retires the delivered notifications of every other
 * Session. `asOf` is the device time just before the request that returned
 * `unreadBySession` was sent: the map describes the server at that moment or
 * later, so a notification delivered by then and absent from it was read.
 * Fire-and-forget: false where the shell lacks the capability, or when the map
 * cannot be described within the contract's bounds; then nothing is retired.
 */
export function reconcileNativeNotifications(
  unreadBySession: unknown,
  asOf: number,
): boolean {
  if (!hasNativeCapability('notifications')) return false;
  if (
    !unreadBySession
    || typeof unreadBySession !== 'object'
    || Array.isArray(unreadBySession)
    || !Number.isFinite(asOf)
  ) {
    return false;
  }
  const unreadSessions: string[] = [];
  for (const [sessionId, count] of Object.entries(unreadBySession)) {
    if (typeof count !== 'number' || !Number.isFinite(count)) return false;
    if (count <= 0) continue;
    // A Session the call could not name would read as read: send nothing.
    if (!sessionId || sessionId.length > NATIVE_RECONCILE_MAX_ID_LENGTH) return false;
    unreadSessions.push(sessionId);
  }
  if (unreadSessions.length > NATIVE_RECONCILE_MAX_SESSIONS) return false;
  void callNative<null>('notifications', 'notifications.reconcile', {
    unreadSessions,
    asOf,
  }).catch(() => {});
  return true;
}

export async function nativeHapticImpact(style: NativeImpactStyle): Promise<boolean> {
  return callHaptics('haptics.impact', { style });
}

export async function nativeHapticNotify(type: NativeNotificationType): Promise<boolean> {
  return callHaptics('haptics.notify', { type });
}

export async function nativeHapticSelection(): Promise<boolean> {
  return callHaptics('haptics.selection', {});
}

async function callHaptics(method: string, params: Record<string, unknown>): Promise<boolean> {
  try {
    const native = bridge() ?? androidCompatibilityBridge();
    if (!native || (native.capabilities.haptics ?? 0) < 1) return false;
    await native.call<null>(method, params);
    return true;
  } catch {
    return false;
  }
}

export async function setNativeOuterScrollLocked(locked: boolean): Promise<boolean> {
  try {
    if (!hasNativeCapability('viewport')) return false;
    await callNative<null>(
      'viewport',
      'viewport.setOuterScrollLocked',
      { locked },
    );
    return true;
  } catch {
    return false;
  }
}

export async function nativeVoicePermission(): Promise<NativeVoicePermission | null> {
  try {
    const result = await callNativeVoice<{ state: NativeVoicePermission }>(
      'voice',
      'voice.permission',
    );
    return result?.state ?? null;
  } catch {
    return null;
  }
}

/** The App can ask iOS for microphone permission natively (`voice.requestPermission`),
 *  without needing WebKit's `navigator.mediaDevices.getUserMedia` (needed under Lockdown Mode). */
export function hasNativeVoicePermissionRequest(): boolean {
  return hasNativeCapability('voicePermissionRequest');
}

/** Asks the App for microphone permission if undetermined and returns the resulting state
 *  (`granted` | `denied` | `prompt`), or `null` when unavailable or refused. */
export async function nativeVoiceRequestPermission(): Promise<NativeVoicePermission | null> {
  if (!hasNativeVoicePermissionRequest()) return null;
  try {
    const result = await callNative<{ state: NativeVoicePermission }>(
      'voicePermissionRequest',
      'voice.requestPermission',
    );
    return result?.state ?? null;
  } catch {
    return null;
  }
}

/** The App records a hold's take itself (ios/Avibe/NativeHoldCapture.swift): 16 kHz mono PCM. */
export function hasNativeVoiceCapture(): boolean {
  return (voiceBridge()?.capabilities.voiceCapture ?? 0) >= 1;
}

/** Gets the App's audio session ready for a take, without starting the microphone. */
export async function nativeVoiceCapturePrepare(): Promise<boolean> {
  try {
    await callNativeVoice('voiceCapture', 'voice.capturePrepare');
    return true;
  } catch {
    return false;
  }
}

export type NativeVoiceCaptureStarted = {
  sampleRate: number;
  /** How long the App took to activate its audio session, and to start the microphone (ms). */
  activateMs?: number;
  engineMs?: number;
  firstBufferMs?: number;
  bufferedBytes?: number;
  deviceFallback?: boolean;
  /** Whether haptics during recording were in force once the input started (`allowed`, `failed`, `refused`). */
  haptics?: string;
  /** Closed input port active when the take started (`built_in`, `bluetooth`, `wired`, `other`). */
  inputPort?: 'built_in' | 'bluetooth' | 'wired' | 'other';
};

/** What a take's App capture says: a chunk of PCM (base64, Int16 little-endian), or its end. */
export type NativeVoiceCaptureEvent = {
  take: string;
  pcm?: string;
  ended?: boolean;
  /** Why the App ended it, when the page did not: `interrupted`, `route`, `background`, … */
  reason?: string;
};

/** Starts the App's microphone for `take`; rejects with the bridge's error when it does not. */
export async function nativeVoiceCaptureStart(
  take: string,
  options?: { deviceUid?: string },
): Promise<NativeVoiceCaptureStarted> {
  const params: Record<string, unknown> = { take };
  if (options?.deviceUid) params.deviceUid = options.deviceUid;
  const started = await callNativeVoice<NativeVoiceCaptureStarted>('voiceCapture', 'voice.captureStart', params);
  if (!started) throw { code: 'unavailable', message: 'The App cannot record.' } satisfies NativeBridgeError;
  return started;
}

export async function nativeVoiceCaptureStop(take: string): Promise<void> {
  try {
    const native = voiceBridge();
    if (native && (native.capabilities.voiceCapture ?? 0) >= 1) {
      await native.call('voice.captureStop', { take });
      return;
    }
    if (hasDesktopNativeVoiceCapture()) {
      await desktopVoiceStop(take);
    }
  } catch {
    // The App ends the take on its own when the page goes.
  }
}

/** Keeps the phone's screen awake while a locked voice take runs (`voiceCapture` 2); a no-op
 *  outside the iOS App or on builds before `voiceCapture` 2. */
export async function nativeVoiceCaptureKeepAwake(enabled: boolean): Promise<boolean> {
  if (!hasNativeCapability('voiceCapture', 2)) return false;
  try {
    await callNative('voiceCapture', 'voice.captureKeepAwake', { enabled });
    return true;
  } catch {
    return false;
  }
}

/** Listens to the App's capture events; null without a native shell. */
export function onNativeVoiceCapture(handler: (event: NativeVoiceCaptureEvent) => void): (() => void) | null {
  const native = voiceBridge();
  if (!native) return null;
  return native.on('voice.capture', (payload) => {
    if (!payload || typeof payload !== 'object') return;
    const event = payload as Partial<NativeVoiceCaptureEvent>;
    if (typeof event.take !== 'string') return;
    handler({
      take: event.take,
      ...(typeof event.pcm === 'string' ? { pcm: event.pcm } : {}),
      ...(event.ended === true ? { ended: true } : {}),
      ...(typeof event.reason === 'string' ? { reason: event.reason } : {}),
    });
  });
}

/** The first `voiceHold` the page names surfaces for. The one build that announced 1
 *  (TestFlight 50.1) could take a tap on the composer for a hold and give it the cue, when it
 *  learnt late that the finger had lifted; from 2 on the App asks the touch itself first. */
export const NATIVE_VOICE_HOLD_VERSION = 2;

/** The App recognises a hold on the surfaces the page names (ios/Avibe/NativeHoldCapture.swift):
 *  it gives the cue at the threshold and has the microphone open from touch-down. */
export function hasNativeVoiceHold(): boolean {
  return hasNativeCapability('voiceHold', NATIVE_VOICE_HOLD_VERSION) && hasNativeVoiceCapture();
}

/** From `voiceHold` 3 (TestFlight 52.1) a surface may say when its microphone may start
 *  (`startAfterMs`) and whether the App may prepare before (`prepare`). An older App refuses a
 *  list that says either. */
export function hasNativeVoiceHoldStart(): boolean {
  return hasNativeCapability('voiceHold', 3) && hasNativeVoiceHold();
}

/** The hold card's starting-microphone state and pre-audio App-end note. `false` brings back the
 *  card without them. */
export const VOICE_HOLD_STARTING_CARD = true;

/** From `voiceHold` 4: the App vibrates and sends `live` only when the first real audio has
 *  arrived, instead of at `recognised`. */
export function hasNativeVoiceHoldLive(): boolean {
  return VOICE_HOLD_STARTING_CARD && hasNativeCapability('voiceHold', 4) && hasNativeVoiceHold();
}

/** A place where a hold may record now, in the WebView's own points. */
export type NativeVoiceHoldSurface = {
  id: string;
  x: number;
  y: number;
  width: number;
  height: number;
  /** A touch here opens no microphone: the App starts its input when it recognises the hold.
   *  Unsaid, the App's default (at touch-down). */
  start?: 'recognition';
  /** The earliest the microphone may start, in ms after touch-down (`voiceHold` 3). Unsaid, the
   *  App's default. */
  startAfterMs?: number;
  /** `start`: the App activates nothing before the microphone starts (`voiceHold` 3). */
  prepare?: 'start';
};

/** The App's answer to a list of surfaces: `ok` (it follows presses there), or why it does not.
 *  `superseded` is a list overtaken by a later one, which stands instead. */
export type NativeVoiceHoldSurfacesAnswer = 'ok' | 'consent' | 'unwatched' | 'superseded' | 'failed';

/** Names the surfaces where a hold may record now (none: the App follows no press), and the
 *  page's hold threshold. */
export async function nativeVoiceHoldSurfaces(
  surfaces: NativeVoiceHoldSurface[],
  holdMs: number,
): Promise<NativeVoiceHoldSurfacesAnswer> {
  try {
    const native = bridge();
    if (!native || !hasNativeVoiceHold()) return 'failed';
    await native.call('voice.holdSurfaces', surfaces.length > 0 ? { surfaces, holdMs } : { surfaces });
    return 'ok';
  } catch (error) {
    const { code, message } = (error ?? {}) as Partial<NativeBridgeError>;
    if (code === 'failed' && (message === 'consent' || message === 'unwatched' || message === 'superseded')) return message;
    return 'failed';
  }
}

/** The App's own timings of a hold (ms from touch-down unless a duration), numbers and states only. */
export type NativeVoiceHoldTimings = Record<string, unknown>;

/** What the App says of a press it follows: a hold was `recognised` (its take waits to be taken),
 *  the microphone went `live` (`voiceHold` 4: first real audio arrived together with the vibration),
 *  the microphone `failed` to start for it, or a taken take's `timings` at its end. */
export type NativeVoiceHoldEvent = {
  phase: 'recognised' | 'live' | 'failed' | 'timings';
  take: string;
  surface?: string;
  step?: string;
  timings?: NativeVoiceHoldTimings;
};

/** Takes a recognised hold's take: its audio, from touch-down, then comes as capture events.
 *  Rejects with the bridge's error when the take is gone. */
export async function nativeVoiceHoldAdopt(take: string): Promise<{ sampleRate: number; timings?: NativeVoiceHoldTimings }> {
  const adopted = await callNative<{ sampleRate: number; timings?: NativeVoiceHoldTimings }>('voiceHold', 'voice.holdAdopt', { take });
  if (!adopted) throw { code: 'unavailable', message: 'The App cannot record.' } satisfies NativeBridgeError;
  return adopted;
}

/** Refuses a hold the page does not see as its own: the App drops what it recorded. */
export async function nativeVoiceHoldReject(take: string): Promise<void> {
  try {
    await callNative('voiceHold', 'voice.holdReject', { take });
  } catch {
    // The App drops a take nobody takes on its own.
  }
}

/** Listens to the App's hold events; null without a native shell. */
export function onNativeVoiceHold(handler: (event: NativeVoiceHoldEvent) => void): (() => void) | null {
  const native = bridge();
  if (!native) return null;
  return native.on('voice.hold', (payload) => {
    if (!payload || typeof payload !== 'object') return;
    const event = payload as Partial<NativeVoiceHoldEvent>;
    if (typeof event.take !== 'string') return;
    if (event.phase !== 'recognised' && event.phase !== 'live' && event.phase !== 'failed' && event.phase !== 'timings') return;
    handler({
      phase: event.phase,
      take: event.take,
      ...(typeof event.surface === 'string' ? { surface: event.surface } : {}),
      ...(typeof event.step === 'string' ? { step: event.step } : {}),
      ...(event.timings && typeof event.timings === 'object' ? { timings: event.timings } : {}),
    });
  });
}

export async function nativePushStatus(
  vapidPublicKey?: string,
): Promise<NativePushStatus | null> {
  const outcome = await nativePushStatusOutcome(vapidPublicKey);
  return outcome.status === 'ok' ? outcome.value : null;
}

export type NativePushStatusOutcome =
  | { status: 'ok'; value: NativePushStatus }
  | { status: 'failed' };

export async function nativePushStatusOutcome(
  vapidPublicKey?: string,
): Promise<NativePushStatusOutcome> {
  try {
    const value = await callNative<NativePushStatus>(
      'push',
      'push.status',
      vapidPublicKey ? { vapidPublicKey } : {},
    );
    return value ? { status: 'ok', value } : { status: 'failed' };
  } catch {
    return { status: 'failed' };
  }
}

export async function nativePushSubscribe(
  vapidPublicKey: string,
  forceResubscribe = false,
): Promise<NativePushSubscription | null> {
  try {
    return await callNative<NativePushSubscription>(
      'push',
      'push.subscribe',
      forceResubscribe
        ? { vapidPublicKey, forceResubscribe: true }
        : { vapidPublicKey },
    );
  } catch {
    return null;
  }
}

export async function nativePushUnsubscribe(): Promise<boolean> {
  const status = (await nativePushUnsubscribeOutcome()).status;
  return status === 'confirmed' || status === 'not_needed';
}

export type NativePushUnsubscribeOutcome =
  | { status: 'confirmed' }
  | { status: 'pending' }
  | { status: 'not_needed' }
  | { status: 'failed' };

/**
 * New shells include `revoke`; `revoked` keeps older Web bundles compatible.
 */
export async function nativePushUnsubscribeOutcome(): Promise<NativePushUnsubscribeOutcome> {
  try {
    const result = await callNative<{
      revoked: boolean;
      revoke?: 'confirmed' | 'pending' | 'not_needed';
    }>(
      'push',
      'push.unsubscribe',
    );
    if (!result) return { status: 'failed' };
    if (
      result.revoke === 'confirmed'
      || result.revoke === 'pending'
      || result.revoke === 'not_needed'
    ) {
      return { status: result.revoke };
    }
    return result.revoked ? { status: 'confirmed' } : { status: 'pending' };
  } catch {
    return { status: 'failed' };
  }
}

// Android owns display only after the instance accepts this exact endpoint.
export async function confirmAndroidPush(endpoint: string): Promise<void> {
  if (isAndroidNativeShell() && hasNativeCapability('push')) {
    await callNative('push', 'push.confirm', { endpoint });
  }
}

export function onNativePushOpened(handler: (path: string) => void): () => void {
  let stop: (() => void) | undefined;
  const watch = watchNativeCompatibilityReady(() => {
    const native = bridgeForCapability('push');
    if (stop || !native || (native.capabilities.push ?? 0) < 1) return;
    // Android push v2 owns the tap handshake in the injected bridge, including for old pages.
    const pageOwnsHandshake = native.platform === 'android' && native.capabilities.push < 2;
    stop = native.on('push.opened', (payload) => {
      if (!payload || typeof payload !== 'object' || !('url' in payload) || typeof payload.url !== 'string') return;
      try {
        const parsed = new URL(payload.url, window.location.origin);
        if (parsed.origin !== window.location.origin) return;
        handler(parsed.pathname + parsed.search + parsed.hash);
        if (pageOwnsHandshake && 'id' in payload && typeof payload.id === 'string') {
          void native.call('push.openedAck', { id: payload.id }).catch(() => {});
        }
      } catch {
        // Ignore malformed navigation payloads from the native shell.
      }
    });
    if (pageOwnsHandshake) void native.call('push.openedReady', {}).catch(() => {});
  });
  return () => { watch?.(); stop?.(); };
}

function isCounter(value: unknown): value is number {
  return typeof value === 'number' && Number.isSafeInteger(value) && value >= 0;
}

function parseNativeDirectStatus(payload: unknown): NativeDirectStatus | null {
  if (!payload || typeof payload !== 'object') return null;
  const { preferred, sequence, closure, path, yes } = payload as {
    preferred?: unknown;
    sequence?: unknown;
    closure?: unknown;
    path?: unknown;
    yes?: unknown;
  };
  if (preferred !== 'tunnel' && preferred !== 'direct') return null;
  if (!isCounter(sequence) || !isCounter(closure)) return null;
  const parsed: NativeDirectStatus = { preferred, sequence, closure, path: parseDirectPathKind(path) };
  if (preferred === 'direct' && yes === 'owed') parsed.yesOwed = true;
  return parsed;
}

function parseDirectPathKind(value: unknown): NativeDirectPathKind | null {
  return value === 'relay' || value === 'ipv4' || value === 'ipv6' ? value : null;
}

/**
 * How long a baseline read may go unanswered before this document shows its
 * streams as unavailable. A proposed display timing for the UI, not a native
 * deadline: the shell may hold its answer longer (while its local proxy gets
 * ready after a resume), and a valid answer that arrives later still counts.
 */
const DIRECT_BASELINE_WAIT_MS = 1500;

// If no newer status arrives after `yes: 'owed'`, the page asks `direct.status`
// again after 4 s and, if that read fails or still says owed, once more after
// 2 s before releasing unconditionally (each fallback wait is capped at 2 s).
// The shell closes an unconfirmed direct path after 3 s; releasing after the
// two fallback checks ensures writes are never held without a bound.
const DIRECT_YES_OWED_POLL_MS = 4_000;
const DIRECT_YES_OWED_RETRY_MS = 2_000;
const DIRECT_YES_OWED_POLL_TIMEOUT_MS = 2_000;

type DirectWriteHold = {
  /** The `sequence` of the `yes: 'owed'` status this hold is armed for. */
  sequence: number;
  /** Increments on each arm, re-arm, or release so stale timers and polls are no-ops. */
  generation: number;
  release: () => void;
  timer: number | null;
  observer: MutationObserver | null;
};

/**
 * Whether this document may open its first SSE stream or terminal socket.
 * `absent`: no `direct` capability, so nothing to wait for. `pending`: a
 * baseline read is out. `ready`: a valid `direct.status()` answer was
 * received; only then may a first stream open, and the state never changes
 * again. `unavailable`: no valid answer yet (the read failed, or has not
 * answered within the wait); nothing opens until one arrives.
 */
export type NativeDirectBaselineState = 'absent' | 'pending' | 'ready' | 'unavailable';

type DirectTracker = {
  state: Exclude<NativeDirectBaselineState, 'absent'>;
  /** The highest closure handled after `ready`, or seen before it. */
  closure: number;
  /** Numbers baseline attempts; only the current one may change the state. */
  attempt: number;
  attemptTimer: number | null;
  /** Counts the times this document was hidden; one read per return. */
  hiddenCount: number;
  /** The `hiddenCount` whose return has already read the status. */
  readForHidden: number;
  closureHandlers: Set<() => void>;
  stateListeners: Set<() => void>;
  /** The latest preference, ordered by `sequence`; null before any. */
  preferred: NativeDirectPreference | null;
  /** The shell's path with that preference (`direct` version 3). */
  path: NativeDirectPathKind | null;
  preferredSequence: number;
  preferenceHandlers: Set<(preferred: NativeDirectPreference, path: NativeDirectPathKind | null) => void>;
  /** Highest `sequence` observed so far, for ordering write-hold transitions. */
  statusSequence: number;
  /** Active write-only hold while `yes: 'owed'` is in force, if any. */
  writeHold: DirectWriteHold | null;
  /** Monotonic generation counter across write-hold transitions. */
  writeHoldGeneration: number;
};

// One per document: a WebView document and each child window load their own
// copy of this module, so each takes its own baseline. Kept outside React so
// a remount cannot take a second one.
let directTracker: DirectTracker | null = null;

function notifyDirectState(tracker: DirectTracker): void {
  for (const listener of Array.from(tracker.stateListeners)) {
    if (tracker.stateListeners.has(listener)) listener();
  }
}

/**
 * Whether this page gives its word for reading ahead of the yes (rendezvous
 * contract, section 6b). Off as shipped: without the word the App opens no
 * window and a path from memory carries on the instance's yes alone, as
 * before `direct` version 4. Everything the word stands on stays below and
 * is tested with the switch on.
 */
export const directWriteHold = { ships: false };

function supportsDirectWriteHold(native: AvibeNative): boolean {
  return directWriteHold.ships && native.platform !== 'desktop' && (native.capabilities.direct ?? 0) >= 4;
}

/**
 * Calls `direct.status`. With `direct` version 4 (non-desktop), carries
 * `{ writes: 'held' }` whenever this document can guarantee that no
 * same-origin non-read leaves while a write hold is active; the shell treats
 * the document's latest status call as its current word. Below version 4, on
 * desktop, or when anything that could bypass the wrapper is active, sends no
 * parameters.
 */
function callDirectStatus(native: AvibeNative): Promise<unknown> {
  if (supportsDirectWriteHold(native) && pageCanHoldWrites()) {
    return native.call<unknown>('direct.status', { writes: 'held' });
  }
  return native.call<unknown>('direct.status');
}

function disconnectWriteHoldObserver(active: DirectWriteHold): void {
  if (!active.observer) return;
  active.observer.disconnect();
  active.observer = null;
}

function releaseDirectWriteHold(tracker: DirectTracker): void {
  const active = tracker.writeHold;
  if (!active) return;
  tracker.writeHold = null;
  tracker.writeHoldGeneration += 1;
  if (active.timer !== null) window.clearTimeout(active.timer);
  disconnectWriteHoldObserver(active);
  active.release();
}

/**
 * Watches for the page ceasing to be able to hold writes while a write hold is
 * open (for example, a same-origin iframe mounting into the document) and
 * sends one plain `direct.status` through `readDirectStatus` so the shell
 * receives a call without `{ writes: 'held' }` and ends reading ahead.
 */
function watchWriteHoldWithdrawal(
  native: AvibeNative,
  tracker: DirectTracker,
  active: DirectWriteHold,
): void {
  disconnectWriteHoldObserver(active);
  const generation = active.generation;
  let withdrawn = false;
  const withdrawIfUnable = () => {
    if (withdrawn || tracker.writeHold?.generation !== generation) return;
    if (pageCanHoldWrites()) return;
    withdrawn = true;
    disconnectWriteHoldObserver(active);
    void readDirectStatus(native).then((status) => {
      if (status) observeDirectStatus(native, tracker, status, true);
    });
  };
  if (!pageCanHoldWrites()) {
    withdrawIfUnable();
    return;
  }
  if (typeof MutationObserver === 'undefined' || typeof document === 'undefined') return;
  const root = document.documentElement ?? document.body;
  if (!root) return;
  const observer = new MutationObserver(withdrawIfUnable);
  active.observer = observer;
  observer.observe(root, {
    childList: true,
    subtree: true,
    attributes: true,
    attributeFilter: ['src'],
  });
}

async function pollDirectStatusBounded(
  native: AvibeNative,
  tracker: DirectTracker,
  timeoutMs: number,
): Promise<void> {
  let timer: number | null = null;
  // Always observe the real answer whenever it settles (even past the cap);
  // the timeout only bounds how long the fallback chain waits before moving on.
  const observed = readDirectStatus(native).then((status) => {
    if (status) observeDirectStatus(native, tracker, status, true);
  });
  try {
    await Promise.race([
      observed,
      new Promise<void>((resolve) => {
        timer = window.setTimeout(resolve, timeoutMs);
      }),
    ]);
  } finally {
    if (timer !== null) window.clearTimeout(timer);
  }
}

function armDirectWriteHoldFallback(
  native: AvibeNative,
  tracker: DirectTracker,
  active: DirectWriteHold,
): void {
  if (active.timer !== null) window.clearTimeout(active.timer);
  const generation = active.generation;
  active.timer = window.setTimeout(() => {
    if (tracker.writeHold?.generation !== generation) return;
    active.timer = null;
    void pollDirectStatusBounded(native, tracker, DIRECT_YES_OWED_POLL_TIMEOUT_MS).then(() => {
      if (tracker.writeHold?.generation !== generation) return;
      active.timer = window.setTimeout(() => {
        if (tracker.writeHold?.generation !== generation) return;
        active.timer = null;
        void pollDirectStatusBounded(native, tracker, DIRECT_YES_OWED_POLL_TIMEOUT_MS).then(() => {
          if (tracker.writeHold?.generation === generation) {
            releaseDirectWriteHold(tracker);
          }
        });
      }, DIRECT_YES_OWED_RETRY_MS);
    });
  }, DIRECT_YES_OWED_POLL_MS);
}

// Orders `yes: 'owed'` transitions strictly by `sequence`: an older or equal
// sequence neither opens, ends, nor re-arms the write hold; a higher sequence
// with `yes: 'owed'` opens (or re-arms for a new return's window); a higher
// sequence without `yes: 'owed'` ends it.
function observeDirectWriteHold(
  native: AvibeNative,
  tracker: DirectTracker,
  status: NativeDirectStatus,
): void {
  if (!supportsDirectWriteHold(native)) return;
  if (status.sequence <= tracker.statusSequence) return;
  tracker.statusSequence = status.sequence;
  if (status.yesOwed) {
    tracker.writeHoldGeneration += 1;
    const generation = tracker.writeHoldGeneration;
    if (tracker.writeHold) {
      tracker.writeHold.sequence = status.sequence;
      tracker.writeHold.generation = generation;
    } else {
      tracker.writeHold = {
        sequence: status.sequence,
        generation,
        release: holdPageWrites(),
        timer: null,
        observer: null,
      };
    }
    armDirectWriteHoldFallback(native, tracker, tracker.writeHold);
    watchWriteHoldWithdrawal(native, tracker, tracker.writeHold);
    return;
  }
  releaseDirectWriteHold(tracker);
}

// Every valid answer and event comes here, whichever attempt or read it
// belongs to. Write-hold transitions run first so any listener reacting to
// preference, baseline, or closure sees the updated hold state. Closure is
// compared only with closure, so order, duplicates, and late replies all
// converge on one action per higher value.
function observeDirectStatus(
  native: AvibeNative,
  tracker: DirectTracker,
  status: NativeDirectStatus,
  fromRead: boolean,
): void {
  observeDirectWriteHold(native, tracker, status);
  observeDirectPreference(tracker, status, fromRead);
  if (tracker.state !== 'ready') {
    // No stream of this document is open yet: a closure only raises the
    // baseline. A valid status answer is the baseline; an event is not.
    tracker.closure = Math.max(tracker.closure, status.closure);
    if (!fromRead) return;
    tracker.state = 'ready';
    if (tracker.attemptTimer !== null) window.clearTimeout(tracker.attemptTimer);
    tracker.attemptTimer = null;
    notifyDirectState(tracker);
    return;
  }
  if (status.closure <= tracker.closure) return;
  tracker.closure = status.closure;
  for (const handler of Array.from(tracker.closureHandlers)) {
    if (tracker.closureHandlers.has(handler)) handler();
  }
}

// The preference and the shell's path, ordered by `sequence`. Their handlers
// hear every change of either, and every status read while the preference is
// `direct` (a resume), so a hand-over skipped earlier can be tried again; they
// decide for themselves whether to act.
function observeDirectPreference(
  tracker: DirectTracker,
  status: NativeDirectStatus,
  fromRead: boolean,
): void {
  if (status.sequence <= tracker.preferredSequence && tracker.preferred !== null) {
    if (!(fromRead && tracker.preferred === 'direct')) return;
  } else {
    const changed = tracker.preferred !== status.preferred || tracker.path !== status.path;
    tracker.preferred = status.preferred;
    tracker.path = status.preferred === 'direct' ? status.path : null;
    tracker.preferredSequence = status.sequence;
    if (!changed && !fromRead) return;
  }
  const preferred = tracker.preferred;
  if (preferred === null) return;
  for (const handler of Array.from(tracker.preferenceHandlers)) {
    if (tracker.preferenceHandlers.has(handler)) handler(preferred, tracker.path);
  }
}

async function readDirectStatus(native: AvibeNative): Promise<NativeDirectStatus | null> {
  try {
    return parseNativeDirectStatus(await callDirectStatus(native));
  } catch {
    return null;
  }
}

/**
 * Starts a baseline attempt, which becomes the current one. An older attempt
 * cannot be cancelled (the bridge has no way to), but it loses its timer and
 * its power to make the state `unavailable`. A valid answer from it still
 * counts, like any observation.
 */
function startBaselineAttempt(native: AvibeNative, tracker: DirectTracker): Promise<unknown> {
  tracker.attempt += 1;
  const attempt = tracker.attempt;
  if (tracker.attemptTimer !== null) window.clearTimeout(tracker.attemptTimer);
  tracker.state = 'pending';
  tracker.attemptTimer = window.setTimeout(() => {
    if (tracker.attempt !== attempt || tracker.state !== 'pending') return;
    tracker.attemptTimer = null;
    tracker.state = 'unavailable';
    notifyDirectState(tracker);
  }, DIRECT_BASELINE_WAIT_MS);
  notifyDirectState(tracker);
  const read = readDirectStatus(native);
  return read.then((status) => {
    if (status) {
      observeDirectStatus(native, tracker, status, true);
      return;
    }
    // A failed read ends only the current attempt, and never a `ready` one.
    if (tracker.attempt !== attempt || tracker.state !== 'pending') return;
    if (tracker.attemptTimer !== null) window.clearTimeout(tracker.attemptTimer);
    tracker.attemptTimer = null;
    tracker.state = 'unavailable';
    notifyDirectState(tracker);
  });
}

/**
 * The longest a return holds the page's requests for the shell's answer.
 * With `direct` version 4, writes are held only once an answer carries
 * `yes: 'owed'` (never speculatively on the call alone); the shell only
 * answers `yes: 'owed'` while it is still holding a return read, well inside
 * this cap. If such an answer ever arrives after the cap, writes are held from
 * that moment.
 */
const DIRECT_RETURN_HOLD_MS = 1_000;

/**
 * Holds this document's new requests until `answered` settles, or
 * DIRECT_RETURN_HOLD_MS at most, and notes how long that was.
 *
 * In the background the phone App closes the port its listener serves and
 * opens it again on the return; the route in WebKit's store still points at
 * it and allows fail-over. A request sent before the port is open again goes
 * by a connection of WebKit's own to the public address, and WebKit then
 * keeps every later request of the page on that connection, where no
 * hand-over can reach it (measured, docs/plans/remote-direct-ios.md section
 * 8). The App holds its `direct.status` answer on a return until the port is
 * open, so that answer is the signal. With no answer in time the requests go
 * as they always did; none fails for the hold.
 */
function holdRequestsForReturn(answered: Promise<unknown>, gateSockets = false): void {
  const started = Date.now();
  const release = holdPageRequests(gateSockets ? { gateSockets: true } : undefined);
  let ended = false;
  const end = () => {
    if (ended) return;
    ended = true;
    window.clearTimeout(timer);
    // Noted before the requests are let go: the session read among them
    // carries it (lib/apiFetch), and the first answer to one of them is the
    // return's first answer.
    const held = Date.now() - started;
    notePageHold(held);
    expectReturnAnswer(started, held);
    release();
  };
  const timer = window.setTimeout(end, DIRECT_RETURN_HOLD_MS);
  if (gateSockets && pageCanHoldWrites()) {
    // This return's call said that the page holds its writes, and that stands until its answer has been
    // read: a page that stood still can outlast the hold above with `yes: 'owed'` on its way to it.
    const releaseWrites = holdPageWrites();
    const bound = window.setTimeout(releaseWrites, DIRECT_YES_OWED_POLL_MS);
    const answerRead = () => {
      window.clearTimeout(bound);
      releaseWrites();
    };
    answered.then(answerRead, answerRead);
  }
  void answered.then(end, end);
}

function directTrackerFor(native: AvibeNative): DirectTracker {
  if (directTracker) return directTracker;
  const tracker: DirectTracker = {
    state: 'pending',
    closure: 0,
    attempt: 0,
    attemptTimer: null,
    // A document installed while hidden has already had its hidden edge, so
    // its first visible return is a return like any other.
    hiddenCount: document.visibilityState === 'visible' ? 0 : 1,
    readForHidden: 0,
    closureHandlers: new Set(),
    stateListeners: new Set(),
    preferred: null,
    path: null,
    preferredSequence: -1,
    preferenceHandlers: new Set(),
    statusSequence: -1,
    writeHold: null,
    writeHoldGeneration: 0,
  };
  directTracker = tracker;

  native.on('direct.transportChanged', (payload) => {
    const status = parseNativeDirectStatus(payload);
    if (status) observeDirectStatus(native, tracker, status, false);
  });

  // One read each time the document is shown again after being hidden.
  // `visibilitychange` and a back-forward-cache `pageshow` for the same return
  // share it. When `ready`, it catches up on a closure whose events were all
  // missed while the App was suspended (the shell holds the answer until its
  // local proxy is ready again). When `unavailable`, it is a new baseline
  // attempt. While an attempt is pending it adds nothing.
  // The phone App's listener closes its port in the background; the desktop
  // app's does not. And only a page whose requests are counted can hold them
  // (`installPageFetchCounting`, `direct` version 2).
  const holdsOnReturn = native.platform !== 'desktop' && nativeDirectHandoverAvailable();
  const gatesSocketsOnReturn = supportsDirectWriteHold(native);
  const onReturn = () => {
    if (tracker.readForHidden === tracker.hiddenCount) return;
    tracker.readForHidden = tracker.hiddenCount;
    let read: Promise<unknown> | null = null;
    if (tracker.state === 'unavailable') {
      read = startBaselineAttempt(native, tracker);
    } else if (tracker.state === 'ready') {
      const status = readDirectStatus(native);
      // Observe before `holdRequestsForReturn` releases so a `yes: 'owed'`
      // write hold is already in place when the return hold lets reads go.
      read = status.then((answer) => {
        if (answer) observeDirectStatus(native, tracker, answer, true);
      });
    }
    if (read && holdsOnReturn) holdRequestsForReturn(read, gatesSocketsOnReturn);
  };
  // On the window, capturing: it runs before every listener on the document,
  // so the hold is in place before another listener of the same return sends
  // a request.
  window.addEventListener('visibilitychange', () => {
    if (document.visibilityState === 'visible') onReturn();
    else tracker.hiddenCount += 1;
  }, true);
  window.addEventListener('pagehide', () => {
    tracker.hiddenCount += 1;
  });
  window.addEventListener('pageshow', (event) => {
    if (event.persisted) onReturn();
  });

  startBaselineAttempt(native, tracker);
  return tracker;
}

/**
 * The shell that answers `direct`: the phone App, or the desktop app in a
 * window of another computer's instance. Only the functions below ask it, so
 * `isNativeShell()` and every other capability stay the phone App's alone.
 */
function directBridge(): AvibeNative | null {
  const native = bridgeOn([...PHONE_PLATFORMS, 'desktop']);
  return native && (native.capabilities.direct ?? 0) >= 1 ? native : null;
}

/** The shell that answers `direct` (the phone App, or a Desktop window of another computer's
 *  instance), for the path choice on 「连接方式」 (src/lib/nativeDirectChoice.ts). */
export function nativeDirectShell(): AvibeNative | null {
  return directBridge();
}

function directVersion(): number {
  return directBridge()?.capabilities.direct ?? 0;
}

/** This page runs in a shell with a direct path of its own (any `direct` version). */
export function nativeDirectAvailable(): boolean {
  return directVersion() >= 1;
}

/**
 * This page is hidden, in a shell with a direct path: it must not send a
 * request of its own in answer to its event stream ending.
 *
 * The phone App closes its listener's port when it goes to the background,
 * and that is what ends the stream. A request sent then goes by a connection
 * of WebKit's own to the public address, and WebKit keeps every later request
 * of the page on it, where no hand-over can reach it (measured,
 * docs/plans/remote-direct-ios.md section 8). Whatever such a request would
 * have fetched is fetched on the return, under the hold: the stream opens
 * again there and its consumers catch up.
 *
 * Everything that reacts to the stream ending asks this, so the rule is one.
 * The desktop app's listener keeps its port; it follows the same rule, and a
 * hidden window catches up when it is shown.
 */
export function nativeDirectPageHidden(): boolean {
  return directVersion() >= 1 && document.visibilityState !== 'visible';
}

/**
 * This document's baseline state. The first call with the `direct`
 * capability starts the baseline read; without it the answer is `absent` and
 * nothing is started.
 */
export function nativeDirectBaselineState(): NativeDirectBaselineState {
  const native = directBridge();
  return native ? directTrackerFor(native).state : 'absent';
}

/** Calls `listener` on every change of `nativeDirectBaselineState()`. */
export function subscribeNativeDirectBaseline(listener: () => void): () => void {
  const native = directBridge();
  if (!native) return () => undefined;
  const tracker = directTrackerFor(native);
  tracker.stateListeners.add(listener);
  return () => {
    tracker.stateListeners.delete(listener);
  };
}

/**
 * A user asked to try again while the baseline is `unavailable`: starts one
 * new attempt. Does nothing while an attempt is pending, once `ready`, or
 * without the capability.
 */
export function retryNativeDirectBaseline(): void {
  const native = directBridge();
  if (!native) return;
  const tracker = directTrackerFor(native);
  if (tracker.state === 'unavailable') startBaselineAttempt(native, tracker);
}

/**
 * Calls `handler` once for each higher `closure` this document observes after
 * its baseline, from an event or from a status read on resume: the shell
 * closed connections for this host because their path was lost. The handler
 * reconnects only what reconnects without repeating an action. A change of
 * the preferred path alone never calls it. Without the `direct` capability
 * this never fires.
 */
export function onNativeDirectClosure(handler: () => void): () => void {
  const native = directBridge();
  if (!native) return () => undefined;
  const tracker = directTrackerFor(native);
  tracker.closureHandlers.add(handler);
  return () => {
    tracker.closureHandlers.delete(handler);
  };
}

/**
 * Calls `handler` with the preference and the shell's path whenever either
 * changes (ordered by `sequence`), and on every status read while the
 * preference is `direct`. Without the `direct` capability this never fires.
 */
export function onNativeDirectPreference(
  handler: (preferred: NativeDirectPreference, path: NativeDirectPathKind | null) => void,
): () => void {
  const native = directBridge();
  if (!native) return () => undefined;
  const tracker = directTrackerFor(native);
  tracker.preferenceHandlers.add(handler);
  return () => {
    tracker.preferenceHandlers.delete(handler);
  };
}

/** This document's latest preference, or null before any (or without `direct`). */
export function nativeDirectPreference(): NativeDirectPreference | null {
  const native = directBridge();
  return native ? directTrackerFor(native).preferred : null;
}

/** The shell's path with the latest preference; null when not known. */
export function nativeDirectPathKind(): NativeDirectPathKind | null {
  const native = directBridge();
  return native ? directTrackerFor(native).path : null;
}

/** The shell reports its path and its changes (`direct` version 3). */
export function nativeDirectPathReported(): boolean {
  return directVersion() >= 3;
}

/** The shell answers `direct.handover` (`direct` version 2). */
export function nativeDirectHandoverAvailable(): boolean {
  return directVersion() >= 2;
}

export type NativeDirectHandoverResult = { closed: number; kept: number; skipped?: string };

// The shell may wait up to 3 s for the connections to go quiet.
const DIRECT_HANDOVER_WAIT_MS = 6000;

/**
 * Asks the shell to close the quiet public connections for this host, so the
 * next connection takes the direct path (`direct.handover`). Null when
 * unsupported, failed, or unanswered within DIRECT_HANDOVER_WAIT_MS.
 */
export async function nativeDirectHandover(): Promise<NativeDirectHandoverResult | null> {
  const native = directBridge();
  if (!native || !nativeDirectHandoverAvailable()) return null;
  let timer: number | null = null;
  try {
    const answer = await Promise.race([
      native.call<unknown>('direct.handover'),
      new Promise<null>((resolve) => {
        timer = window.setTimeout(() => resolve(null), DIRECT_HANDOVER_WAIT_MS);
      }),
    ]);
    if (!answer || typeof answer !== 'object') return null;
    const { closed, kept, skipped } = answer as { closed?: unknown; kept?: unknown; skipped?: unknown };
    if (!isCounter(closed) || !isCounter(kept)) return null;
    return typeof skipped === 'string' ? { closed, kept, skipped } : { closed, kept };
  } catch {
    return null;
  } finally {
    if (timer !== null) window.clearTimeout(timer);
  }
}

/** For the Settings line: the preference, and the App's own path if it has one. */
export type NativeDirectPathSnapshot = {
  preferred: NativeDirectPreference;
  path: NativeDirectPathKind | null;
  /** For an IPv4 or IPv6 path: whether its far end is on a local network
   *  (`local`) or not (`global`). Null for the relay, or when not reported. */
  scope: 'local' | 'global' | null;
  /** The path's round-trip time in ms, when the shell measured it. */
  rttMs: number | null;
  /** The last new connection's race, if the shell recorded one. */
  lastConnection: NativeDirectConnection | null;
};

/** One new connection's race between the direct path and the public origin:
 *  how long each took to be ready (ms), or what became of it, and which won. */
export type NativeDirectConnection = {
  direct: number | 'none' | 'failed' | 'timeout' | 'cancelled';
  public: number | 'none' | 'failed' | 'timeout' | 'cancelled';
  winner: 'direct' | 'public' | 'none';
};

function parseDirectLeg(value: unknown): NativeDirectConnection['direct'] | null {
  if (isCounter(value)) return value;
  return value === 'none' || value === 'failed' || value === 'timeout' || value === 'cancelled'
    ? value
    : null;
}

function parseDirectConnection(value: unknown): NativeDirectConnection | null {
  if (!value || typeof value !== 'object') return null;
  const { direct, public: publicLeg, winner } = value as { direct?: unknown; public?: unknown; winner?: unknown };
  const directLeg = parseDirectLeg(direct);
  const publicParsed = parseDirectLeg(publicLeg);
  if (directLeg === null || publicParsed === null) return null;
  if (winner !== 'direct' && winner !== 'public' && winner !== 'none') return null;
  return { direct: directLeg, public: publicParsed, winner };
}

/** Reads `direct.status()` once for display. Null without `direct` or on failure. */
export async function readNativeDirectPath(): Promise<NativeDirectPathSnapshot | null> {
  const native = directBridge();
  if (!native) return null;
  try {
    const answer = await callDirectStatus(native);
    const status = parseNativeDirectStatus(answer);
    if (!status) return null;
    if (directTracker) observeDirectWriteHold(native, directTracker, status);
    const connections = (answer as { connections?: unknown }).connections;
    const last = Array.isArray(connections) && connections.length > 0
      ? parseDirectConnection(connections[connections.length - 1])
      : null;
    const { path_scope: scope, rtt_ms: rttMs } = answer as { path_scope?: unknown; rtt_ms?: unknown };
    // Both belong to the path the status names; without one they are not shown.
    const named = status.path !== null;
    return {
      preferred: status.preferred,
      path: status.path,
      scope: named && status.path !== 'relay' && (scope === 'local' || scope === 'global') ? scope : null,
      rttMs: named && isCounter(rttMs) && rttMs > 0 ? rttMs : null,
      lastConnection: last,
    };
  } catch {
    return null;
  }
}

/** `appLock.status` (ui/src/lib/appLockContract.ts); the caller parses the payload. */
export async function nativeAppLockStatus(): Promise<unknown> {
  return callNative<unknown>('appLock', 'appLock.status');
}

/** `appLock.setPolicy`; the shell verifies the device owner before it saves. */
export async function nativeAppLockSetPolicy(policy: string): Promise<unknown> {
  return callNative<unknown>('appLock', 'appLock.setPolicy', { policy });
}


export type NativeLiveActivitySetting = { enabled: boolean; systemEnabled: boolean };
export type NativeLiveActivityAvatar =
  | { kind: 'mascot' }
  | { kind: 'emoji'; emoji: string; hue: number }
  | { kind: 'image'; url: string }
  | null;
export type NativeLiveActivityObservation = {
  sessionId: string;
  agentName: string;
  sessionTitle: string | null;
  running: boolean;
  partner?: boolean;
  avatar?: NativeLiveActivityAvatar;
} | { sessionId: null };

export function nativeLiveActivitySetting() {
  return callNative<NativeLiveActivitySetting>('lockScreenProgress', 'liveActivity.setting');
}

export function nativeLiveActivitySetSetting(enabled: boolean) {
  return callNative<NativeLiveActivitySetting>('lockScreenProgress', 'liveActivity.setSetting', { enabled });
}

export function nativeLiveActivityObserve(observation: NativeLiveActivityObservation) {
  const capability: NativeCapability = hasNativeCapability('lockScreenProgress')
    ? 'lockScreenProgress'
    : 'turnObservation';
  // Shells older than lockScreenProgress v2 reject any key past the four v1 fields.
  const payload = observation.sessionId === null || hasNativeCapability('lockScreenProgress', 2)
    ? observation
    : {
      sessionId: observation.sessionId,
      agentName: observation.agentName,
      sessionTitle: observation.sessionTitle,
      running: observation.running,
    };
  return callNative<{ ok: true }>(capability, 'liveActivity.observe', payload);
}

export function nativeLiveActivityOpenSettings() {
  return callNative<{ ok: true }>('lockScreenProgress', 'liveActivity.openSettings');
}

export type NativePageReloadReason = 'upgrade_reload' | 'login_redirect' | 'error_reload';
export type NativeStreamReconnectReason = 'link_ended' | 'error' | 'liveness' | 'other';

/** The phone App counts page-initiated reloads and live-stream reconnects (`pageDiagnostics` v1).
 *  False on Desktop, browsers, and older phone shells. */
export function nativePageDiagnosticsAvailable(): boolean {
  return hasNativeCapability('pageDiagnostics');
}

/** Tells the phone App why this page is about to reload itself (once, before the load).
 *  Fire-and-forget; never throws; no-op outside a phone App with `pageDiagnostics`. */
export function reportNativePageReloadReason(reason: NativePageReloadReason): boolean {
  if (!nativePageDiagnosticsAvailable()) return false;
  const native = bridge();
  if (!native) return false;
  void native.call<unknown>('page.reloadReason', { reason }).catch(() => {});
  return true;
}

/** Tells the phone App that the live event stream completed a reconnect cycle.
 *  Fire-and-forget; never throws; no-op outside a phone App with `pageDiagnostics`. */
export function reportNativeStreamReconnect(reason: NativeStreamReconnectReason): boolean {
  if (!nativePageDiagnosticsAvailable()) return false;
  const native = bridge();
  if (!native) return false;
  void native.call<unknown>('page.streamReconnect', { reason }).catch(() => {});
  return true;
}
