import type {
  SigningAddresses,
  VaultSignedOperationContext,
  VaultWebAuthnRegistrationPayload,
} from '@/context/ApiContext';
import type { BlindBox, ProtectedRecordEnvelope, SignatureResult, SignatureScheme } from './vaultCrypto';

/** The schemes the sandbox signs with: a 32-byte digest for secp256k1, the exact message for `ed25519`. */
export type VaultSandboxSignScheme = SignatureScheme | 'ed25519';

/**
 * Check that a sealed Solana keypair is what was asked for: an Ed25519 record whose authenticated
 * metadata names the same 32-byte public key the sandbox reported. A sandbox that cannot create
 * Ed25519 keys returns a secp256k1 record instead, so the result itself is the evidence, not a
 * version number. Nothing is saved from a result that fails this check.
 */
function assertEd25519Record(sealed: VaultSandboxSealResult): VaultSandboxSealResult {
  const publicKey = sealed.publicKey;
  let recordMeta: unknown;
  try {
    recordMeta = (JSON.parse(sealed.envelope.wrap_meta) as { record_meta?: unknown }).record_meta;
  } catch {
    recordMeta = undefined;
  }
  const meta = recordMeta && typeof recordMeta === 'object' ? (recordMeta as Record<string, unknown>) : null;
  if (
    typeof publicKey !== 'string' || !/^[0-9a-f]{64}$/.test(publicKey)
    || !meta || meta.kind !== 'keypair' || meta.curve !== 'ed25519' || meta.public_key !== publicKey
  ) {
    throw new VaultSandboxError('sandbox_curve_unsupported', 'The sandbox did not create an Ed25519 keypair record');
  }
  return sealed;
}
import {
  VAULT_SANDBOX_EXPECTED_BUILD_HASH,
  VAULT_SANDBOX_VERSION,
  VAULT_SANDBOX_RELEASE_PATH,
  VAULT_SANDBOX_IFRAME_URL,
  VAULT_SANDBOX_IFRAME_RESOURCE_PATH,
  VAULT_SANDBOX_MANIFEST_PATH,
  VAULT_SANDBOX_ORIGIN,
  VAULT_SANDBOX_PINNED_MANIFEST,
  VAULT_SANDBOX_REQUIRED_RESOURCE_PATHS,
} from './vaultSandboxManifest';
import { assertVaultEntryAvailable } from './vaultEntry';
import { recordVaultPasskeyOutcome, vaultPasskeyHandoff } from './vaultBrowserHandoff';
import { canRunDesktopVaultPasskey } from './desktopShell';
import {
  parseVaultPasskeySandboxDiagnostics,
  reportVaultPasskeyHandoff,
  reportVaultPasskeyUnlockFailure,
  type VaultPasskeyDiagnosticFlow,
  type VaultPasskeySandboxDiagnostics,
  type VaultPasskeyStage,
} from './vaultPasskeyDiagnostics';
import i18next from 'i18next';

import { openLinkInNewContext } from './pwaNavigation';
import {
  getVaultSandboxAppearance,
  registerVaultSandboxAppearanceSink,
  type VaultSandboxAppearance,
} from './vaultSandboxAppearance';
import { getVaultSandboxPolicy, refreshVaultSandboxPolicy, type VaultSessionPolicy } from './vaultSandboxPolicy';
import { buildVaultConfirmSurface, type VaultConfirmSurface } from './vaultConfirmSurface';
import {
  parsePolicyDowngradeResult,
  POLICY_DOWNGRADE_OP,
  type PolicyDowngradeContext,
  type PolicyDowngradeResult,
} from './vaultPolicyWire';
import {
  parseStandardRevealResult,
  STANDARD_REVEAL_OP,
  type StandardRevealContext,
  type StandardRevealResult,
} from './vaultStandardRevealWire';
import {
  parseStandardUpgradeAuthorizeResult,
  parseStandardUpgradeCompleteResult,
  parseStandardUpgradeKeyCompleteResult,
  parseStandardUpgradeKeyVerifyResult,
  parseStandardUpgradeSessionBegin,
  STANDARD_UPGRADE_AUTHORIZE_OP,
  STANDARD_UPGRADE_BEGIN_OP,
  STANDARD_UPGRADE_CANCEL_OP,
  STANDARD_UPGRADE_COMPLETE_OP,
  STANDARD_UPGRADE_KEY_AUTHORIZE_OP,
  STANDARD_UPGRADE_KEY_BEGIN_OP,
  STANDARD_UPGRADE_KEY_CANCEL_OP,
  STANDARD_UPGRADE_KEY_COMPLETE_OP,
  STANDARD_UPGRADE_KEY_OPS,
  STANDARD_UPGRADE_KEY_VERIFY_OP,
  STANDARD_UPGRADE_OPS,
  type StandardUpgradeAuthorizeResult,
  type StandardUpgradeBlindBoxItem,
  type StandardUpgradeCompleteResult,
  type StandardUpgradeContext,
  type StandardUpgradeKeyCompleteResult,
  type StandardUpgradeKeyContext,
  type StandardUpgradeKeyMode,
  type StandardUpgradeKeyVerifyContext,
  type StandardUpgradeKeyVerifyResult,
  type StandardUpgradeSealedEnvelope,
  type StandardUpgradeSessionBegin,
} from './vaultStandardUpgradeWire';
import { parseProtectedHdSealResult, type ProtectedHdSealResult } from './vaultProtectedHd';
import {
  PASSKEY_ROTATE_AUTHORIZE_OP,
  PASSKEY_ROTATE_CANCEL_OP,
  PASSKEY_ROTATE_CREATE_OP,
  PASSKEY_ROTATE_OPS,
  PASSKEY_ROTATE_RESOLVE_EXPIRED_OP,
  PASSKEY_ROTATE_REVOKE_OP,
  PASSKEY_ROTATE_VERIFY_OP,
  normalizeExistingAaguid,
  parsePasskeyRotateAuthorizeResult,
  parsePasskeyRotateCreateOrRevokeResult,
  parsePasskeyRotateRevokeResult,
  parsePasskeyRotateVerifyResult,
  type PasskeyRotateAuthorizeContext,
  type PasskeyRotateAuthorizeResult,
  type PasskeyRotateCreateOrRevokeResult,
  type PasskeyRotateExpiredFlow,
  type PasskeyRotateExpiredOutcome,
  type PasskeyRotateRecordInput,
  type PasskeyRotateRevokeResult,
  type PasskeyRotateRevokeSampleRecord,
  type PasskeyRotateSampleRecord,
  type PasskeyRotateUiContext,
  type PasskeyRotateVerifyContext,
  type PasskeyRotateVerifyResult,
} from './vaultPasskeyChangeWire';

const CHANNEL = 'avibe.vault.crypto';
const VERSION = 2;
// Protocol v2 operation surface (vault-sandbox #9): `unseal`→`reveal`, `releaseDEK`→`approveRelease`.
const REQUIRED_OPS = ['status', 'setup', 'unlock', 'lock', 'seal', 'reveal', 'sign', 'approveRelease'] as const;
const DEFAULT_TIMEOUT_MS = 15_000;
// Downloading and hashing the pinned sandbox release before a frame or window opens. Its own bound,
// longer than an RPC's: the bundle is large and a slow link is not tampering.
const INTEGRITY_TIMEOUT_MS = 60_000;
// Ops that may raise an in-sandbox card (confirm / passkey / plaintext display) can sit open for
// as long as the user takes to act, so they get the long ceremony timeout regardless of tier.
const INTERACTIVE_TIMEOUT_MS = 5 * 60_000;
// Cadence for refreshing the parent surface attestation while an embedded card is up. This remains
// useful for compatibility and diagnostics, but high-risk authorization itself is completed in a
// top-level sandbox window and does not trust parent hit-test claims.
const SURFACE_REFRESH_INTERVAL_MS = 10_000;

// Ops a newer pinned build may add. Each is checked against the build's capabilities when used,
// never added to REQUIRED_OPS: an older pin that lacks one must keep unlock/sign/reveal working.
type OptionalSandboxOp =
  | typeof POLICY_DOWNGRADE_OP
  | typeof STANDARD_REVEAL_OP
  | typeof PROTECTED_HD_OP
  | (typeof STANDARD_UPGRADE_OPS)[number]
  | (typeof STANDARD_UPGRADE_KEY_OPS)[number]
  | (typeof PASSKEY_ROTATE_OPS)[number]
  | typeof PASSKEY_ROTATE_REVOKE_OP
  | typeof PASSKEY_ROTATE_RESOLVE_EXPIRED_OP;
/** Protected seed-phrase wallets (contract rev0.7): offered only when the pinned build lists it. */
export const PROTECTED_HD_OP = 'sealHdWallet' as const;
// The pinned sandbox's own ceremony deadline (35 minutes, so a person can write the words down
// without racing a clock; auto-lock no longer ends the attempt) plus a short grace for its terminal reply.
const PROTECTED_HD_TIMEOUT_MS = 2_105_000;
type VaultSandboxOp = (typeof REQUIRED_OPS)[number] | OptionalSandboxOp | 'handshake';
type ParentOnlySandboxOp = 'set-appearance';
// The operations that may open a sandbox window or ask for the passkey; how each ends tells whether
// a desktop shell that runs them itself still can (`recordVaultPasskeyOutcome`).
const PASSKEY_OPS: ReadonlySet<VaultSandboxOp> = new Set<VaultSandboxOp>([
  'setup',
  'unlock',
  'seal',
  'reveal',
  'sign',
  'approveRelease',
  POLICY_DOWNGRADE_OP,
  STANDARD_REVEAL_OP,
  STANDARD_UPGRADE_AUTHORIZE_OP,
  STANDARD_UPGRADE_KEY_AUTHORIZE_OP,
  STANDARD_UPGRADE_KEY_VERIFY_OP,
  PASSKEY_ROTATE_AUTHORIZE_OP,
  PASSKEY_ROTATE_CREATE_OP,
  PASSKEY_ROTATE_VERIFY_OP,
  PROTECTED_HD_OP,
]);

function diagnosticFlowForSandboxOp(op: VaultSandboxOp): VaultPasskeyDiagnosticFlow {
  switch (op) {
    case 'unlock':
      return 'unlock';
    case 'reveal':
      return 'reveal';
    case 'approveRelease':
      return 'approve_release';
    case 'sign':
      return 'sign';
    case 'seal':
      return 'seal';
    case PROTECTED_HD_OP:
      return 'hd_wallet';
    case POLICY_DOWNGRADE_OP:
      return 'policy';
    case STANDARD_REVEAL_OP:
      return 'standard_reveal';
    case STANDARD_UPGRADE_AUTHORIZE_OP:
    case STANDARD_UPGRADE_KEY_AUTHORIZE_OP:
    case STANDARD_UPGRADE_KEY_VERIFY_OP:
      return 'standard_upgrade';
    case PASSKEY_ROTATE_AUTHORIZE_OP:
    case PASSKEY_ROTATE_VERIFY_OP:
      return 'passkey_change';
    default:
      return 'unknown';
  }
}
// Cancels that an in-app failure produces too, so they count toward the same in-a-row rule as a
// passkey cancel: the protected seed-phrase window turns every WebAuthn refusal into its own cancel.
function cancelMayBeFailure(op: VaultSandboxOp, error: unknown): boolean {
  const code = typeof error === 'object' && error !== null ? (error as { code?: unknown }).code : undefined;
  return op === PROTECTED_HD_OP && code === 'authorization_cancelled';
}

// A reserved window that is still open when the sandbox iframe reports `authorization_window_closed`
// never paired and was never closed by the user (one that reads closed was closed by the user or
// declined by the app while it was not in front). Close the lingering popup and switch to the
// browser on the first occurrence instead of waiting for two stalls.
function openWindowPairingFailed(reserved: ReservedWindow | undefined, error: unknown): boolean {
  const code = typeof error === 'object' && error !== null ? (error as { code?: unknown }).code : undefined;
  return reserved !== undefined && code === 'authorization_window_closed' && !reserved.windowClosed();
}

// Steps that end early once their reserved window has closed and no answer came within the grace,
// instead of waiting out the frame's 30-second pairing timeout. Each of these finishes as soon as
// its window confirms (the sandbox then only computes and answers, nothing more on screen or from
// the user), and dropping a late answer is safe: their signed contexts are minted per attempt, so
// a retry starts clean.
// - A reveal is not one of them: after its window confirms, the value is shown (in the frame, or in
//   that window kept open), and the answer comes only after the user is done with it.
// - Nor a signature: its context is the request's own and the sandbox records it as used when it
//   signs, so dropping a late signature would leave a request this page can no longer sign.
// - Nor a seed-phrase wallet, whose late answer may follow words the user has already written down.
const ENDS_WITH_ITS_WINDOW: ReadonlySet<VaultSandboxOp> = new Set<VaultSandboxOp>([
  'approveRelease',
  POLICY_DOWNGRADE_OP,
  STANDARD_REVEAL_OP,
  STANDARD_UPGRADE_AUTHORIZE_OP,
  STANDARD_UPGRADE_KEY_AUTHORIZE_OP,
  STANDARD_UPGRADE_KEY_VERIFY_OP,
  PASSKEY_ROTATE_AUTHORIZE_OP,
  PASSKEY_ROTATE_VERIFY_OP,
]);
// The sandbox window closes itself after a confirmed step, just before its answer reaches this page.
const WINDOW_CLOSED_GRACE_MS = 3_000;
const WINDOW_CLOSED_POLL_MS = 250;
type PendingRequest = {
  resolve: (value: unknown) => void;
  reject: (err: Error) => void;
  timer: number;
};

type SandboxBuild = {
  sandboxVersion?: string;
  buildHash?: string;
};

type ReadyMessage = {
  type: 'ready';
  channel: typeof CHANNEL;
  version: typeof VERSION;
  build?: SandboxBuild;
  capabilities?: { operations?: string[] };
};

type TerminalMessage =
  | { channel: typeof CHANNEL; version: typeof VERSION; id: string; ok: true; result: unknown }
  | {
      channel: typeof CHANNEL;
      version: typeof VERSION;
      id: string;
      ok: false;
      error: {
        code?: string;
        message?: string;
        retryable?: boolean;
        diagnostics?: unknown;
        madePasskey?: boolean;
        driftedCopyIndices?: unknown;
        driftedDiagnostics?: unknown;
      } | string;
    };

/** Sandbox→parent one-way notification (protocol v2 §6.4). */
type EventMessage = {
  channel: typeof CHANNEL;
  version: typeof VERSION;
  kind: 'event';
  event: 'vault.state' | 'ui.show' | 'ui.hide';
  payload?: unknown;
};

export type VaultSandboxState = 'needs-setup' | 'locked' | 'unlocked';

export type VaultStateReason = 'unlock' | 'renew' | 'manual-lock' | 'auto-lock' | 'unload';

/** The `vault.state` event payload — the single clock the parent mirrors (protocol v2 §6.4). */
export type VaultStateEvent = {
  state: VaultSandboxState;
  expiresAt?: number | null;
  reason: VaultStateReason;
};

export type VaultSandboxStatusResult = {
  state: VaultSandboxState;
  expiresAt?: number | null;
  freshSetup?: boolean;
  policy?: VaultSessionPolicy;
  session?: { expiresAt?: number; strict?: boolean };
};

export type VaultSandboxSetupResult = {
  wrapMeta: string;
  rpId: string;
  credentialId: string;
  authzRegistration?: VaultWebAuthnRegistrationPayload;
  state: 'unlocked';
  expiresAt?: number;
  policy?: VaultSessionPolicy;
};

export type VaultSandboxFailoverKeyInfo = {
  credentialId?: string;
  providerId?: string | null;
  createdAt?: string | null;
  label?: string;
};

type SerializedUnlockUiContext = {
  keys: Array<{
    credentialId?: string;
    label?: string;
    providerId?: string | null;
    createdAt?: string;
  }>;
};

/**
 * Serialize optional passkey display metadata into `vault-sandbox#72`'s strict `uiContext` wire shape
 * (`{ keys: [...] }`, max 2 entries, omitting `createdAt` when null/empty/unparseable so strict
 * `parseOptionalUnlockUiContext` never rejects it).
 */
function serializeUnlockUiContext(
  passkeyKeys: readonly VaultSandboxFailoverKeyInfo[] | undefined,
): SerializedUnlockUiContext | undefined {
  if (!passkeyKeys || passkeyKeys.length === 0) return undefined;
  const keys = passkeyKeys.slice(0, 2).map((entry) => {
    const out: SerializedUnlockUiContext['keys'][number] = {};
    if (typeof entry.credentialId === 'string' && entry.credentialId.length > 0) {
      out.credentialId = entry.credentialId;
    }
    if (typeof entry.label === 'string' && entry.label.length > 0) {
      out.label = entry.label.slice(0, 128);
    }
    if (entry.providerId !== undefined) {
      out.providerId = entry.providerId;
    }
    if (
      typeof entry.createdAt === 'string'
      && entry.createdAt.length > 0
      && entry.createdAt.length <= 64
      && Number.isFinite(Date.parse(entry.createdAt))
    ) {
      out.createdAt = entry.createdAt;
    }
    return out;
  });
  return { keys };
}

export type VaultSandboxUnlockResult = {
  state: 'unlocked';
  expiresAt?: number;
  wrapMeta?: string;
  policy?: VaultSessionPolicy;
  copyIndex?: number;
  credentialId?: string;
  otherCopyCorrupt?: boolean;
  probeFp?: string;
  rootUnlockProof?: string;
  rootSha256?: string;
  driftedCopyIndices?: number[];
  driftedDiagnostics?: VaultPasskeySandboxDiagnostics[];
};

export type VaultSandboxProtectedOpUnlockMeta = {
  copyIndex?: number;
  probeFp?: string;
  rootUnlockProof?: string;
  rootSha256?: string;
  driftedCopyIndices?: number[];
  driftedDiagnostics?: VaultPasskeySandboxDiagnostics[];
};

function parseDriftedCopyIndices(value: unknown): number[] | undefined {
  if (!Array.isArray(value) || value.length === 0) return undefined;
  const seen = new Set<number>();
  for (const item of value) {
    if (typeof item === 'number' && Number.isInteger(item) && item >= 0 && item < 16) {
      seen.add(item);
    }
  }
  return seen.size > 0 ? Array.from(seen).sort((a, b) => a - b) : undefined;
}

function parseDriftedDiagnosticsList(value: unknown): VaultPasskeySandboxDiagnostics[] | undefined {
  if (!Array.isArray(value) || value.length === 0) return undefined;
  const parsed: VaultPasskeySandboxDiagnostics[] = [];
  for (const entry of value) {
    const clean = parseVaultPasskeySandboxDiagnostics(entry);
    if (clean) parsed.push(clean);
  }
  return parsed.length > 0 ? parsed : undefined;
}

/**
 * Strip untrusted keys from optional `driftedCopyIndices` and `driftedDiagnostics` entries
 * returned by `vault-sandbox#72/#73` on successful in-window failover so callers forward only
 * closed, allowlisted fields.
 */
function sanitizeDriftedFailoverResult<
  T extends { driftedCopyIndices?: unknown; driftedDiagnostics?: unknown },
>(result: T): T {
  if (!result || typeof result !== 'object') return result;
  const hasIndices = 'driftedCopyIndices' in result && result.driftedCopyIndices !== undefined;
  const hasDiagnostics = 'driftedDiagnostics' in result && result.driftedDiagnostics !== undefined;
  if (!hasIndices && !hasDiagnostics) return result;
  return {
    ...result,
    ...(hasIndices ? { driftedCopyIndices: parseDriftedCopyIndices(result.driftedCopyIndices) } : {}),
    ...(hasDiagnostics ? { driftedDiagnostics: parseDriftedDiagnosticsList(result.driftedDiagnostics) } : {}),
  };
}

export type VaultSandboxSealResult = {
  envelope: ProtectedRecordEnvelope;
  establishingVmk: boolean;
  publicKey?: string;
  addresses?: SigningAddresses;
};

/** One member of a batch `approveRelease` — the sandbox releases one blind box per item. */
export type ApproveReleaseItem = {
  material: ProtectedUnlockMaterialLike;
  context: VaultSignedOperationContext;
};

export type VaultSandboxSigningContext = Record<string, unknown>;

export class VaultSandboxError extends Error {
  readonly code: string;
  readonly retryable: boolean;
  readonly diagnostics?: VaultPasskeySandboxDiagnostics;
  readonly madePasskey?: boolean;
  readonly driftedCopyIndices?: number[];
  readonly driftedDiagnostics?: VaultPasskeySandboxDiagnostics[];

  constructor(
    code: string,
    message: string,
    retryable = false,
    diagnostics?: VaultPasskeySandboxDiagnostics,
    madePasskey?: boolean,
    driftedCopyIndices?: number[],
    driftedDiagnostics?: VaultPasskeySandboxDiagnostics[],
  ) {
    super(message);
    this.name = 'VaultSandboxError';
    this.code = code;
    this.retryable = retryable;
    if (diagnostics) this.diagnostics = diagnostics;
    if (typeof madePasskey === 'boolean') this.madePasskey = madePasskey;
    if (driftedCopyIndices?.length) this.driftedCopyIndices = driftedCopyIndices;
    if (driftedDiagnostics?.length) this.driftedDiagnostics = driftedDiagnostics;
  }
}

let generationController = new AbortController();
const clients = new Set<VaultSandboxClient>();
type ReservedWindow = VaultAuthorizationWindow & {
  ready: Promise<void>;
  assertOpen: () => void;
  /** The window itself reads closed: the user closed it, or the app declined to show it. */
  windowClosed: () => boolean;
  /** Subscribe to the 10 s `about:blank` stalled-load watchdog for this window. */
  onLoadStalled: (listener: (error: VaultSandboxError) => void) => () => void;
  /** Non-null once the stalled-load watchdog has fired and closed this window. */
  stalledError: () => VaultSandboxError | null;
};
const authorizationWindows = new Map<string, ReservedWindow>();
// Retains the stalled-window error for windows whose 10 s `about:blank` load watchdog fired
// before the caller's RPC reached `send()` (e.g. while awaiting `getVaultSandboxClient()` or
// `/begin`), so `send()` still surfaces `authorization_window_stalled` instead of `sandbox_reset`.
const stalledAuthorizationWindows = new Map<string, VaultSandboxError>();
let singleton: Promise<VaultSandboxClient> | null = null;
let activeClient: VaultSandboxClient | null = null;
// Bumped on every reset. A create() that started before a reset checks this after its handshake:
// if it advanced, the client handshook under the pre-reset (stale) policy and is discarded instead
// of being adopted, so a reset takes effect even for an in-flight client creation.
let clientGeneration = 0;

// Module-level so subscribers survive client recreation (a singleton reset on error) and can
// register before any client exists — the active client forwards every `vault.state` event here.
const vaultStateListeners = new Set<(event: VaultStateEvent) => void>();

/**
 * Subscribe to sandbox `vault.state` events (unlock / renew / lock transitions). This is the
 * single clock the parent renders off of — {@link useProtectedVault} wires one listener that
 * mirrors state + `expiresAt`. Returns an unsubscribe function.
 */
export function subscribeVaultStateEvents(listener: (event: VaultStateEvent) => void): () => void {
  vaultStateListeners.add(listener);
  return () => {
    vaultStateListeners.delete(listener);
  };
}

function isObject(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value != null && !Array.isArray(value);
}

function randomId(): string {
  const bytes = crypto.getRandomValues(new Uint8Array(16));
  return [...bytes].map((byte) => byte.toString(16).padStart(2, '0')).join('');
}

export type VaultAuthorizationWindow = {
  id: string;
  close: () => void;
  /** Whether the underlying popup window itself reports closed. */
  windowClosed?: () => boolean;
  /**
   * Detaches this still-open popup from Sandbox #1 so `resetVaultSandboxClient()` does not close
   * it, then returns a launcher that hops the SAME popup through `about:blank` to unload Sandbox #1
   * before navigating to the clean fragment-only sandbox URL for cold Sandbox #2 once called after
   * reset. Returns `null` if the popup is already closed.
   */
  detachForColdReload?: () => (() => VaultAuthorizationWindow | null) | null;
};

const AUTHORIZATION_WINDOW = { width: 520, height: 760 };

/** The secure window's size and place: always the same size, centered over the Avibe window and kept
 *  on that window's screen (screen coordinates are negative on a display left of or above the primary
 *  one), so it opens where the person looks. A browser may still nudge it. */
export function authorizationWindowFeatures(): string {
  const { width, height } = AUTHORIZATION_WINDOW;
  const outerWidth = window.outerWidth || window.innerWidth || width;
  const outerHeight = window.outerHeight || window.innerHeight || height;
  const screen = window.screen as Screen & { availLeft?: number; availTop?: number };
  const minX = screen?.availLeft ?? 0;
  const minY = screen?.availTop ?? 0;
  const maxX = screen?.availWidth ? minX + screen.availWidth - width : Number.POSITIVE_INFINITY;
  const maxY = screen?.availHeight ? minY + screen.availHeight - height : Number.POSITIVE_INFINITY;
  const clamp = (value: number, min: number, max: number) => Math.round(Math.max(min, Math.min(value, Math.max(min, max))));
  const left = clamp((window.screenX ?? 0) + (outerWidth - width) / 2, minX, maxX);
  const top = clamp((window.screenY ?? 0) + (outerHeight - height) / 2, minY, maxY);
  return `popup,width=${width},height=${height},left=${left},top=${top}`;
}

/** While the reserved blank window waits for verification, it says so instead of staying empty.
 *  Plain text in our own about:blank document; it is replaced by the pinned sandbox on navigation. */
function showWindowLoading(popup: Window): void {
  try {
    const doc = popup.document;
    const text = i18next.t('vaults.sandboxLoading');
    doc.title = text;
    const dark = getVaultSandboxAppearance().theme === 'dark';
    doc.documentElement.style.colorScheme = dark ? 'dark' : 'light';
    const body = doc.body ?? doc.documentElement.appendChild(doc.createElement('body'));
    body.style.cssText = 'margin:0;min-height:100vh;display:flex;align-items:center;justify-content:center;'
      + 'font:14px system-ui,sans-serif;background:Canvas;color:GrayText';
    const line = doc.createElement('p');
    line.textContent = text;
    body.replaceChildren(line);
  } catch {
    // A window this page cannot write to stays blank; verification is unaffected.
  }
}

const COLD_BLANK_UNLOAD_POLL_MS = 15;
const COLD_BLANK_UNLOAD_FALLBACK_MS = 2_000;
const COLD_BLANK_UNLOAD_LOADING_MAX_MS = 5_000;
const AUTHORIZATION_WINDOW_LOAD_TIMEOUT_MS = 10_000;
const AUTHORIZATION_WINDOW_LOAD_POLL_MS = 250;

function isPopupClosed(popup: Window): boolean {
  try {
    return popup.closed;
  } catch {
    return true;
  }
}

function isSameOriginAboutBlank(popup: Window): boolean {
  try {
    return popup.location.href === 'about:blank';
  } catch {
    return false;
  }
}

function isSameOriginAboutBlankCommitted(popup: Window): boolean {
  try {
    return popup.location.href === 'about:blank' && popup.document.readyState === 'complete';
  } catch {
    return false;
  }
}

function isSameOriginAboutBlankLoading(popup: Window): boolean {
  try {
    return popup.location.href === 'about:blank' && popup.document.readyState !== 'complete';
  } catch {
    return false;
  }
}

/** Forces a true full-document unload of Sandbox #1 by hopping through `about:blank` before
 *  navigating to the clean fragment-only sandbox URL. Built `vault-sandbox` forbids any query
 *  string on its versioned document URL, so a query cache-buster cannot be used. */
async function waitForColdBlankUnload(popup: Window, signal: AbortSignal): Promise<void> {
  if (signal.aborted || isPopupClosed(popup)) {
    throw new VaultSandboxError('sandbox_reset', 'Sandbox authorization was cancelled', true);
  }
  popup.location.replace('about:blank');
  if (signal.aborted || isPopupClosed(popup)) {
    throw new VaultSandboxError('sandbox_reset', 'Sandbox authorization was cancelled', true);
  }
  if (isSameOriginAboutBlankCommitted(popup)) {
    showWindowLoading(popup);
    return;
  }

  let pollTimer: ReturnType<typeof setInterval> | null = null;
  let fallbackTimer: ReturnType<typeof setTimeout> | null = null;
  let loadingMaxTimer: ReturnType<typeof setTimeout> | null = null;
  let onAbort: (() => void) | null = null;
  const cleanup = (): void => {
    if (pollTimer !== null) {
      clearInterval(pollTimer);
      pollTimer = null;
    }
    if (fallbackTimer !== null) {
      clearTimeout(fallbackTimer);
      fallbackTimer = null;
    }
    if (loadingMaxTimer !== null) {
      clearTimeout(loadingMaxTimer);
      loadingMaxTimer = null;
    }
    if (onAbort !== null) {
      signal.removeEventListener('abort', onAbort);
      onAbort = null;
    }
  };

  try {
    await new Promise<void>((resolve, reject) => {
      let settled = false;
      const finishResolve = (): void => {
        if (settled) return;
        settled = true;
        cleanup();
        resolve();
      };
      const finishReject = (): void => {
        if (settled) return;
        settled = true;
        cleanup();
        reject(new VaultSandboxError('sandbox_reset', 'Sandbox authorization was cancelled', true));
      };
      onAbort = (): void => finishReject();
      signal.addEventListener('abort', onAbort, { once: true });
      if (signal.aborted || isPopupClosed(popup)) {
        finishReject();
        return;
      }

      pollTimer = setInterval(() => {
        if (signal.aborted || isPopupClosed(popup)) {
          finishReject();
          return;
        }
        if (isSameOriginAboutBlankCommitted(popup)) {
          showWindowLoading(popup);
          finishResolve();
        }
      }, COLD_BLANK_UNLOAD_POLL_MS);

      fallbackTimer = setTimeout(() => {
        if (signal.aborted || isPopupClosed(popup)) {
          finishReject();
          return;
        }
        if (isSameOriginAboutBlankCommitted(popup)) {
          showWindowLoading(popup);
          finishResolve();
          return;
        }
        if (isSameOriginAboutBlankLoading(popup)) {
          return;
        }
        finishResolve();
      }, COLD_BLANK_UNLOAD_FALLBACK_MS);

      loadingMaxTimer = setTimeout(() => {
        if (signal.aborted || isPopupClosed(popup)) {
          finishReject();
          return;
        }
        if (isSameOriginAboutBlankCommitted(popup)) {
          showWindowLoading(popup);
        }
        finishResolve();
      }, COLD_BLANK_UNLOAD_LOADING_MAX_MS);
    });
  } finally {
    cleanup();
  }
}

function bindAuthorizationPopup(popup: Window, forceDocumentReload: boolean): ReservedWindow {
  const id = randomId();
  const generation = clientGeneration;
  const signal = generationController.signal;
  const windowController = new AbortController();
  const forwardAbort = (): void => windowController.abort();
  if (signal.aborted) {
    windowController.abort();
  } else {
    signal.addEventListener('abort', forwardAbort, { once: true });
  }
  let closed = false;
  let detached = false;
  let loadStallError: VaultSandboxError | null = null;
  const loadStallListeners = new Set<(error: VaultSandboxError) => void>();
  let loadPollTimer: number | null = null;
  let loadDeadlineTimer: number | null = null;
  const stopLoadWatchdog = (): void => {
    if (loadPollTimer !== null) {
      window.clearInterval(loadPollTimer);
      loadPollTimer = null;
    }
    if (loadDeadlineTimer !== null) {
      window.clearTimeout(loadDeadlineTimer);
      loadDeadlineTimer = null;
    }
  };
  const windowClosed = (): boolean => isPopupClosed(popup);
  const close = (): void => {
    stopLoadWatchdog();
    loadStallListeners.clear();
    closed = true;
    authorizationWindows.delete(id);
    stalledAuthorizationWindows.delete(id);
    windowController.abort();
    if (detached) return;
    try { if (!popup.closed) popup.close(); } catch { /* Already closed. */ }
  };
  const startLoadWatchdog = (): void => {
    if (closed || detached || windowClosed() || !isSameOriginAboutBlank(popup)) return;
    stopLoadWatchdog();
    const isDisarmed = (): boolean => {
      if (closed || detached || windowClosed() || !isSameOriginAboutBlank(popup)) {
        stopLoadWatchdog();
        return true;
      }
      return false;
    };
    loadPollTimer = window.setInterval(() => {
      isDisarmed();
    }, AUTHORIZATION_WINDOW_LOAD_POLL_MS);
    loadDeadlineTimer = window.setTimeout(() => {
      if (isDisarmed()) return;
      const err = new VaultSandboxError('authorization_window_stalled', 'The secure window did not load in time', true);
      loadStallError = err;
      const listeners = [...loadStallListeners];
      close();
      if (listeners.length === 0) {
        stalledAuthorizationWindows.set(id, err);
      } else {
        for (const listener of listeners) listener(err);
      }
    }, AUTHORIZATION_WINDOW_LOAD_TIMEOUT_MS);
  };
  const onLoadStalled = (listener: (error: VaultSandboxError) => void): (() => void) => {
    if (loadStallError) {
      listener(loadStallError);
      return () => {};
    }
    loadStallListeners.add(listener);
    return () => {
      loadStallListeners.delete(listener);
    };
  };
  const stalledError = (): VaultSandboxError | null => loadStallError;
  const assertOpen = (): void => {
    if (closed || detached || windowClosed() || generation !== clientGeneration) {
      throw new VaultSandboxError('sandbox_reset', 'Sandbox authorization was cancelled', true);
    }
  };
  const ready = (
    forceDocumentReload
      ? Promise.all([
        verifyVaultSandboxIntegrity(windowController.signal),
        waitForColdBlankUnload(popup, windowController.signal),
      ])
      : verifyVaultSandboxIntegrity(windowController.signal)
  ).then(() => {
    assertOpen();
    const url = new URL(VAULT_SANDBOX_IFRAME_URL);
    // Built vault-sandbox forbids any query string on its versioned document URL, so
    // parameters stay strictly fragment-only; cold reloads unload Sandbox #1 via about:blank.
    url.search = '';
    url.hash = new URLSearchParams({ mode: 'authorize', id, ...getVaultSandboxAppearance() }).toString();
    popup.location.replace(url.toString());
    startLoadWatchdog();
  }).catch((error: unknown) => {
    stopLoadWatchdog();
    windowController.abort();
    const cancelled = closed || detached || windowClosed() || generation !== clientGeneration;
    if (!detached) {
      try { if (!popup.closed) popup.close(); } catch { /* Already closed. */ }
    }
    if (cancelled) throw new VaultSandboxError('sandbox_reset', 'Sandbox authorization was cancelled', true);
    throw error;
  }).finally(() => {
    signal.removeEventListener('abort', forwardAbort);
  });
  void ready.catch(() => undefined); // The eventual RPC observes this rejection.
  const detachForColdReload = (): (() => VaultAuthorizationWindow | null) | null => {
    if (closed || detached || windowClosed()) return null;
    stopLoadWatchdog();
    loadStallListeners.clear();
    detached = true;
    authorizationWindows.delete(id);
    windowController.abort();
    return () => {
      if (windowClosed()) return null;
      return bindAuthorizationPopup(popup, true);
    };
  };
  const handle: ReservedWindow = {
    id,
    close,
    ready,
    assertOpen,
    windowClosed,
    onLoadStalled,
    stalledError,
    detachForColdReload,
  };
  authorizationWindows.set(id, handle);
  return handle;
}

/** Reserve user activation without loading protected code. Each popup is inert
 * until its own verification finishes. The RPC awaits that result by id, so a
 * failed/cancelled popup can never silently fall back to an unverified window. */
export function openVaultAuthorizationWindow(
  flow: VaultPasskeyDiagnosticFlow = 'approval',
): VaultAuthorizationWindow | null {
  assertVaultEntryAvailable();
  const popup = openLinkInNewContext('about:blank', authorizationWindowFeatures());
  if (!popup) {
    // A desktop shell that hosts these windows refused one: its passkey steps can't run here.
    const error = new VaultSandboxError('authorization_popup_blocked', 'The app did not open the sandbox window');
    reportVaultPasskeyUnlockFailure(error.code, { flow });
    if (recordVaultPasskeyOutcome(error)) reportVaultPasskeyHandoff('approval', 'window_open', error.code);
    return null;
  }
  showWindowLoading(popup);
  return bindAuthorizationPopup(popup, false);
}

function base64(bytes: ArrayBuffer): string {
  return btoa(String.fromCharCode(...new Uint8Array(bytes)));
}

async function sha256Subresource(value: ArrayBuffer): Promise<string> {
  return `sha256-${base64(await crypto.subtle.digest('SHA-256', value))}`;
}

function failIntegrity(message: string): never {
  throw new VaultSandboxError('sandbox_integrity_failed', message);
}

/** The release could not be downloaded in time, or at all. Nothing was verified or opened; trying
 *  again verifies afresh. A device the browser reports offline is `sandbox_offline`, so it is not told
 *  its network is slow; any other failure (slow, lost or blocked) is `sandbox_unreachable`. Never used
 *  for a byte or identity mismatch. */
function failUnreachable(message: string): never {
  const offline = typeof navigator !== 'undefined' && navigator.onLine === false;
  throw new VaultSandboxError(offline ? 'sandbox_offline' : 'sandbox_unreachable', message, true);
}

/** The pinned resources the verified document itself loads under browser-enforced SRI (its script
 *  and stylesheet): every one except the document. A test over the pinned release checks that the
 *  document names each with the pin's integrity. Only these may be revalidated from the HTTP cache
 *  (`no-cache`: the host is still asked each time and answers 304, without a second download); the
 *  manifest and the document stay `no-store`, so a build that is not published yet, or a changed
 *  document, is never answered from a cache. */
const SRI_LOADED_RESOURCE_PATHS: ReadonlySet<string> = new Set(
  VAULT_SANDBOX_REQUIRED_RESOURCE_PATHS.filter((path) => path !== VAULT_SANDBOX_IFRAME_RESOURCE_PATH),
);

/** No successful cache: every new frame or parent-created popup checks again,
 * hashing every byte against the pin. Hash the manifest bytes too; redirects,
 * CORS/parse/identity failures are never an invitation to trust a mutable endpoint
 * or downgrade protected custody. A download that fails or runs out of time is
 * `sandbox_unreachable`, or `sandbox_offline` when the browser reports the device offline (both
 * retryable), never reported as a mismatch. */
export async function verifyVaultSandboxIntegrity(signal?: AbortSignal): Promise<void> {
  const controller = new AbortController();
  const abort = (): void => controller.abort();
  signal?.addEventListener('abort', abort, { once: true });
  if (signal?.aborted) abort();
  let timedOut = false;
  const timer = setTimeout(() => { timedOut = true; abort(); }, INTEGRITY_TIMEOUT_MS);
  try {
    if (typeof window === 'undefined' || typeof crypto === 'undefined' || !crypto.subtle) {
      failIntegrity('Sandbox integrity requires Web Crypto in a browser context');
    }
    const pin = VAULT_SANDBOX_PINNED_MANIFEST;
    const resources: Record<string, string> = pin.resources;
    if (pin.schema !== 1 || pin.algorithm !== 'sha256' || VAULT_SANDBOX_ORIGIN !== 'https://sandbox.avibe.bot'
      || !/^[a-f0-9]{64}$/.test(pin.buildHash)
      || !VAULT_SANDBOX_REQUIRED_RESOURCE_PATHS.includes(VAULT_SANDBOX_IFRAME_RESOURCE_PATH)
      || VAULT_SANDBOX_REQUIRED_RESOURCE_PATHS.some((path) => !path.startsWith(VAULT_SANDBOX_RELEASE_PATH)
        || !/^sha256-[A-Za-z0-9+/]{43}=$/.test(resources[path]))) {
      failIntegrity('Invalid locally pinned sandbox release');
    }
    const verify = async (path: string, expected: string): Promise<ArrayBuffer> => {
      const url = `${VAULT_SANDBOX_ORIGIN}${path}`;
      let response: Response;
      let bytes: ArrayBuffer;
      try {
        // A redirect is never followed: `manual` returns it as an opaque response, refused below
        // as a mismatch, where `error` would be indistinguishable from a lost connection.
        response = await fetch(url, {
          cache: SRI_LOADED_RESOURCE_PATHS.has(path) ? 'no-cache' : 'no-store',
          mode: 'cors', credentials: 'omit', redirect: 'manual', signal: controller.signal,
        });
      } catch {
        failUnreachable(`Sandbox resource could not be downloaded: ${path}`);
      }
      if (response.status !== 200 || response.redirected || response.url !== url || response.type !== 'cors') {
        failIntegrity(`Sandbox resource was missing, redirected, or not CORS-readable: ${path}`);
      }
      try {
        bytes = await response.arrayBuffer();
      } catch {
        failUnreachable(`Sandbox resource download did not finish: ${path}`);
      }
      if (await sha256Subresource(bytes) !== expected) failIntegrity(`Sandbox resource hash mismatch: ${path}`);
      return bytes;
    };
    const manifestBytes = await verify(VAULT_SANDBOX_MANIFEST_PATH, pin.manifestHash);
    const manifest = JSON.parse(new TextDecoder().decode(manifestBytes)) as unknown;
    if (!isObject(manifest) || manifest.buildHash !== pin.buildHash || manifest.sandboxOrigin !== pin.sandboxOrigin
      || manifest.schema !== pin.schema || manifest.algorithm !== pin.algorithm
      || JSON.stringify(manifest.resources) !== JSON.stringify(pin.resources)) failIntegrity('Sandbox manifest identity mismatch');
    await Promise.all(VAULT_SANDBOX_REQUIRED_RESOURCE_PATHS.map((path) => verify(path, resources[path])));
    if (controller.signal.aborted) failUnreachable('Sandbox verification timed out');
  } catch (error) {
    if (signal?.aborted) throw new VaultSandboxError('sandbox_reset', 'Sandbox verification was cancelled', true);
    // A mismatch found before the deadline stays a mismatch; anything else the deadline cut short
    // (a body still being read or parsed) is a slow connection.
    if (error instanceof VaultSandboxError) throw error;
    if (timedOut) failUnreachable('Sandbox verification timed out');
    failIntegrity('Unable to verify the pinned sandbox release. Check connectivity and update Avibe if necessary.');
  } finally {
    clearTimeout(timer);
    signal?.removeEventListener('abort', abort);
    controller.abort();
  }
}

function serializeSandboxError(
  error:
    | {
        code?: string;
        message?: string;
        retryable?: boolean;
        diagnostics?: unknown;
        madePasskey?: boolean;
        driftedCopyIndices?: unknown;
        driftedDiagnostics?: unknown;
      }
    | string,
): VaultSandboxError {
  if (typeof error === 'string') return new VaultSandboxError('sandbox_error', error);
  return new VaultSandboxError(
    typeof error?.code === 'string' ? error.code : 'sandbox_error',
    typeof error?.message === 'string' ? error.message : 'Sandbox request failed',
    Boolean(error?.retryable),
    parseVaultPasskeySandboxDiagnostics(error?.diagnostics),
    typeof error?.madePasskey === 'boolean' ? error.madePasskey : undefined,
    parseDriftedCopyIndices(error?.driftedCopyIndices),
    parseDriftedDiagnosticsList(error?.driftedDiagnostics),
  );
}

function parseReadyMessage(data: unknown): ReadyMessage | null {
  if (!isObject(data)) return null;
  if (data.type !== 'ready' || data.channel !== CHANNEL || data.version !== VERSION) return null;
  return data as ReadyMessage;
}

function parseTerminalMessage(data: unknown): TerminalMessage | null {
  if (!isObject(data)) return null;
  if (data.channel !== CHANNEL || data.version !== VERSION || typeof data.id !== 'string') return null;
  if (data.ok === true && 'result' in data) return data as TerminalMessage;
  if (data.ok === false && 'error' in data) return data as TerminalMessage;
  return null;
}

function parseEventMessage(data: unknown): EventMessage | null {
  if (!isObject(data)) return null;
  if (data.channel !== CHANNEL || data.version !== VERSION || data.kind !== 'event') return null;
  if (data.event !== 'vault.state' && data.event !== 'ui.show' && data.event !== 'ui.hide') return null;
  return data as EventMessage;
}

function parseVaultStateEvent(payload: unknown): VaultStateEvent | null {
  if (!isObject(payload)) return null;
  const state = payload.state;
  if (state !== 'needs-setup' && state !== 'locked' && state !== 'unlocked') return null;
  const reason = payload.reason;
  const validReason =
    reason === 'unlock' || reason === 'renew' || reason === 'manual-lock' || reason === 'auto-lock' || reason === 'unload';
  return {
    state,
    reason: validReason ? reason : 'manual-lock',
    expiresAt: typeof payload.expiresAt === 'number' && Number.isFinite(payload.expiresAt) ? payload.expiresAt : null,
  };
}

/**
 * One-shot IntersectionObserver reading of an element's on-screen visibility, mirroring the sandbox's
 * own self-check (`trackVisibility` occlusion detection where the engine supports it, ratio fallback
 * otherwise) so the parent attests visibility the same way the sandbox measures itself. Resolves on
 * the first observer entry or a short timeout so it never hangs.
 */
function observeElementVisibility(target: Element): Promise<{ ratio: number; visible: boolean }> {
  if (typeof IntersectionObserver === 'undefined') return Promise.resolve({ ratio: 0, visible: false });
  return new Promise((resolve) => {
    let settled = false;
    let timer = 0;
    const finish = (entry?: IntersectionObserverEntry): void => {
      if (settled) return;
      settled = true;
      window.clearTimeout(timer);
      observer.disconnect();
      if (!entry) {
        resolve({ ratio: 0, visible: false });
        return;
      }
      const isVisible = (entry as IntersectionObserverEntry & { isVisible?: boolean }).isVisible;
      resolve({
        ratio: entry.intersectionRatio,
        visible: isVisible === undefined ? entry.intersectionRatio >= 0.99 : isVisible === true,
      });
    };
    const observer = new IntersectionObserver((entries) => finish(entries[0]), {
      threshold: [0, 0.99, 1],
      trackVisibility: true,
      delay: 100,
    } as IntersectionObserverInit);
    observer.observe(target);
    timer = window.setTimeout(() => finish(), 250);
  });
}

export class VaultSandboxClient {
  private iframe: HTMLIFrameElement;
  private backdrop: HTMLDivElement | null = null;
  private pending = new Map<string, PendingRequest>();
  private readyPromise: Promise<ReadyMessage>;
  private handshaken = false;
  private modalVisible = false;
  // Ids of in-flight interactive requests whose launcher card keeps the iframe expanded. While the
  // modal is up, optional geometry evidence is refreshed; final high-risk authorization happens in
  // the top-level sandbox window and never trusts a parent hit-test claim.
  private interactiveRequests = new Set<string>();
  private surfaceRefreshTimer: number | null = null;
  private destroyed = false;
  private cancelReady: (() => void) | null = null;
  private unregisterAppearanceSink: (() => void) | null = null;

  private constructor(iframe: HTMLIFrameElement) {
    this.iframe = iframe;
    this.readyPromise = this.waitForReady();
    window.addEventListener('message', this.handleMessage);
    clients.add(this);
  }

  static async create(): Promise<VaultSandboxClient> {
    assertVaultEntryAvailable();
    // Snapshot the reset generation so we can discard this client if a reset lands mid-creation.
    const generation = clientGeneration;
    await verifyVaultSandboxIntegrity(generationController.signal);
    if (generation !== clientGeneration) throw new VaultSandboxError('sandbox_reset', 'Sandbox was reset during verification', true);
    const iframe = document.createElement('iframe');
    iframe.title = 'Avibe protected vault sandbox';
    iframe.allow = 'publickey-credentials-get; publickey-credentials-create; clipboard-write';
    iframe.referrerPolicy = 'no-referrer';
    iframe.style.position = 'fixed';
    iframe.style.top = '50%';
    iframe.style.left = '50%';
    iframe.style.transform = 'translate(-50%, -50%)';
    iframe.style.border = '0';
    iframe.style.background = 'transparent';
    iframe.style.zIndex = '2147483647';
    iframe.style.colorScheme = 'normal';
    iframe.style.borderRadius = '16px';
    iframe.style.overflow = 'hidden';
    iframe.style.boxShadow = 'none';
    // At rest the sandbox is a headless RPC worker: keep it in the DOM (so
    // postMessage works) but 0-sized + hidden so it never covers the app. It
    // only expands to a centered modal while the sandbox asks for its slot via
    // a `ui.show` event — see setModalVisible().
    iframe.style.width = '0';
    iframe.style.height = '0';
    iframe.style.visibility = 'hidden';
    iframe.style.pointerEvents = 'none';

    const client = new VaultSandboxClient(iframe);
    iframe.src = VAULT_SANDBOX_IFRAME_URL;
    document.body.appendChild(iframe);
    try {
      await client.handshake();
      if (generation !== clientGeneration) throw new VaultSandboxError('sandbox_reset', 'Sandbox client was reset during creation', true);
      activeClient = client;
      client.unregisterAppearanceSink = registerVaultSandboxAppearanceSink((appearance) => {
        if (activeClient === client) client.setAppearance(appearance);
      });
      return client;
    } catch (error) {
      client.destroy();
      throw error;
    }
  }

  private get target(): Window {
    this.assertLive();
    const target = this.iframe.contentWindow;
    if (!target) throw new VaultSandboxError('sandbox_unavailable', 'Sandbox iframe is unavailable', true);
    return target;
  }

  private assertLive(): void {
    if (this.destroyed) throw new VaultSandboxError('sandbox_reset', 'Sandbox client was reset', true);
  }

  private ensureBackdrop(): HTMLDivElement {
    if (this.backdrop?.isConnected) return this.backdrop;
    const backdrop = document.createElement('div');
    backdrop.setAttribute('aria-hidden', 'true');
    backdrop.style.position = 'fixed';
    backdrop.style.inset = '0';
    backdrop.style.background = 'rgba(0, 0, 0, 0.5)';
    backdrop.style.zIndex = '2147483646';
    backdrop.style.pointerEvents = 'auto';
    document.body.insertBefore(backdrop, this.iframe);
    this.backdrop = backdrop;
    return backdrop;
  }

  // Expand to a lightweight centered modal while the sandbox holds its slot (`ui.show`), otherwise
  // collapse to a hidden 0-size worker (`ui.hide`) so silent R1/R2 ops never cover the app. Driven
  // by sandbox events, not per-call flags — a silent operation emits no `ui.show` and stays hidden.
  private setModalVisible(visible: boolean): void {
    this.modalVisible = visible;
    if (visible) {
      this.ensureBackdrop();
    } else {
      this.backdrop?.remove();
      this.backdrop = null;
    }
    this.iframe.style.width = visible ? 'min(440px, 92vw)' : '0';
    this.iframe.style.height = visible ? 'min(640px, 88vh)' : '0';
    this.iframe.style.visibility = visible ? 'visible' : 'hidden';
    this.iframe.style.pointerEvents = visible ? 'auto' : 'none';
    this.iframe.style.boxShadow = visible ? '0 24px 80px rgba(15, 23, 42, 0.38)' : 'none';
    // The expanded modal is the sandbox's on-screen confirm surface. Attest it to the sandbox while
    // it's up, and stop once it collapses (protocol v2 §6.6). Refresh starts only after this
    // expansion so the measurement reflects the visible modal, not the 0-size headless worker.
    if (visible) {
      this.startSurfaceRefresh();
    } else {
      this.stopSurfaceRefresh();
    }
  }

  /**
   * Measure the sandbox iframe in the parent (embedder) document and package geometry/observer
   * evidence for compatibility and diagnostics. No parent hit-test claim is sent because the
   * embedder is not a trusted security authority for the final authorization.
   */
  private async measureSurface(): Promise<VaultConfirmSurface | null> {
    if (typeof window === 'undefined' || !this.iframe.isConnected) return null;
    const rect = this.iframe.getBoundingClientRect();
    const style = window.getComputedStyle(this.iframe);
    const observed = await observeElementVisibility(this.iframe);
    return buildVaultConfirmSurface({
      frameWidth: rect.width,
      frameHeight: rect.height,
      intersectionRatio: observed.ratio,
      visibleByIntersectionObserver: observed.visible,
      opacity: style.opacity,
      pointerEvents: style.pointerEvents,
      sampledAt: Date.now(),
    });
  }

  private startSurfaceRefresh(): void {
    this.stopSurfaceRefresh();
    // Emit once immediately (right after the modal expanded) then on a fixed cadence well under the
    // sandbox's 60 s staleness cap, so a fresh attestation is always waiting when the user confirms.
    void this.emitSurfaceAttestation();
    this.surfaceRefreshTimer = window.setInterval(() => {
      void this.emitSurfaceAttestation();
    }, SURFACE_REFRESH_INTERVAL_MS);
  }

  private stopSurfaceRefresh(): void {
    if (this.surfaceRefreshTimer !== null) {
      window.clearInterval(this.surfaceRefreshTimer);
      this.surfaceRefreshTimer = null;
    }
  }

  /**
   * Refresh the parent surface attestation for every in-flight interactive request via a
   * `confirm.surface` event carrying the live rpc request id (protocol v2 §6.6 / §13). One
   * measurement is shared across all active ceremonies (in practice the modal hosts one at a time).
   */
  private async emitSurfaceAttestation(): Promise<void> {
    if (this.interactiveRequests.size === 0) return;
    const surface = await this.measureSurface();
    if (!surface) return;
    // The set may have drained (request settled) while we awaited the observer reading.
    for (const id of [...this.interactiveRequests]) {
      this.postSurfaceEvent(id, surface);
    }
  }

  private postSurfaceEvent(id: string, surface: VaultConfirmSurface): void {
    try {
      this.target.postMessage(
        { channel: CHANNEL, version: VERSION, kind: 'event', event: 'confirm.surface', id, surface },
        VAULT_SANDBOX_ORIGIN,
      );
    } catch {
      // The iframe may be mid-teardown or already removed; the next real request surfaces staleness.
    }
  }

  private waitForReady(): Promise<ReadyMessage> {
    return new Promise((resolve, reject) => {
      const cleanup = (): void => {
        window.clearTimeout(timer);
        window.removeEventListener('message', onMessage);
        this.cancelReady = null;
      };
      const timer = window.setTimeout(() => {
        cleanup();
        reject(new VaultSandboxError('sandbox_ready_timeout', 'Sandbox did not become ready', true));
      }, DEFAULT_TIMEOUT_MS);
      this.cancelReady = () => {
        cleanup();
        reject(new VaultSandboxError('sandbox_reset', 'Sandbox client was reset', true));
      };
      const onMessage = (event: MessageEvent) => {
        if (event.origin !== VAULT_SANDBOX_ORIGIN || event.source !== this.iframe.contentWindow) return;
        const ready = parseReadyMessage(event.data);
        if (!ready) return;
        cleanup();
        const operations = ready.capabilities?.operations ?? [];
        const missing = REQUIRED_OPS.filter((op) => !operations.includes(op));
        if (ready.build?.buildHash !== VAULT_SANDBOX_EXPECTED_BUILD_HASH || ready.build?.sandboxVersion !== VAULT_SANDBOX_VERSION) {
          reject(new VaultSandboxError('sandbox_build_mismatch', 'Sandbox build hash does not match the pinned manifest'));
        } else if (missing.length > 0) {
          reject(new VaultSandboxError('sandbox_capability_mismatch', `Sandbox is missing operations: ${missing.join(', ')}`));
        } else {
          resolve(ready);
        }
      };
      window.addEventListener('message', onMessage);
    });
  }

  private handleMessage = (event: MessageEvent): void => {
    if (event.origin !== VAULT_SANDBOX_ORIGIN || event.source !== this.iframe.contentWindow) return;
    const eventMessage = parseEventMessage(event.data);
    if (eventMessage) {
      if (!this.handshaken) return;
      this.handleEvent(eventMessage);
      return;
    }
    const reply = parseTerminalMessage(event.data);
    if (!reply) return;
    const pending = this.pending.get(reply.id);
    if (!pending) return;
    this.pending.delete(reply.id);
    this.interactiveRequests.delete(reply.id);
    window.clearTimeout(pending.timer);
    // Safety net: if the sandbox errored out of a card without emitting `ui.hide`, collapse once
    // the last in-flight request settles so a stale modal can't strand the app behind a backdrop.
    if (this.pending.size === 0 && this.modalVisible) this.setModalVisible(false);
    if (reply.ok) {
      pending.resolve(reply.result);
    } else {
      pending.reject(serializeSandboxError(reply.error));
    }
  };

  private handleEvent(message: EventMessage): void {
    if (message.event === 'ui.show') {
      this.setModalVisible(true);
      return;
    }
    if (message.event === 'ui.hide') {
      this.setModalVisible(false);
      return;
    }
    const state = parseVaultStateEvent(message.payload);
    if (!state) return;
    for (const listener of [...vaultStateListeners]) listener(state);
  }

  private async handshake(): Promise<void> {
    await this.readyPromise;
    // Pull the daemon-persisted policy so the very first ceremony runs under the configured
    // window/strict values; best-effort — a failure leaves the default policy in place.
    await refreshVaultSandboxPolicy();
    this.assertLive();
    const result = await this.request<unknown>(
      'handshake',
      {
        parentOrigin: window.location.origin,
        nonce: randomId(),
        expectedBuildHash: VAULT_SANDBOX_EXPECTED_BUILD_HASH,
        appearance: getVaultSandboxAppearance(),
        policy: getVaultSandboxPolicy(),
      },
      { timeoutMs: DEFAULT_TIMEOUT_MS },
    );
    if (!isObject(result) || result.accepted !== true || result.sandboxOrigin !== VAULT_SANDBOX_ORIGIN
      || result.channel !== CHANNEL || result.version !== VERSION || !isObject(result.build)
      || result.build.buildHash !== VAULT_SANDBOX_EXPECTED_BUILD_HASH || result.build.sandboxVersion !== VAULT_SANDBOX_VERSION) {
      throw new VaultSandboxError('sandbox_build_mismatch', 'Sandbox handshake did not accept the pinned release');
    }
    this.assertLive();
    this.handshaken = true;
    this.setAppearance(getVaultSandboxAppearance());
  }

  setAppearance(appearance: VaultSandboxAppearance): void {
    if (!this.handshaken) return;
    try {
      this.target.postMessage(
        {
          channel: CHANNEL,
          version: VERSION,
          id: randomId(),
          op: 'set-appearance' satisfies ParentOnlySandboxOp,
          payload: appearance,
        },
        VAULT_SANDBOX_ORIGIN,
      );
    } catch {
      // The iframe may be mid-navigation or already removed; the next real
      // sandbox request will surface availability errors if the client is stale.
    }
  }

  private async request<T>(
    op: VaultSandboxOp,
    payload?: unknown,
    options: { timeoutMs?: number; interactive?: boolean; authorizationWindow?: string } = {},
    staticSeal = false,
  ): Promise<T> {
    if (!PASSKEY_OPS.has(op)) return this.send<T>(op, payload, options);
    // The page already moved to the browser: never start a step that can only fail again.
    if (vaultPasskeyHandoff() === 'fallback') {
      throw new VaultSandboxError('sandbox_browser_required', 'Continue this protected Vault step in the browser');
    }
    const reserved = options.authorizationWindow ? authorizationWindows.get(options.authorizationWindow) : undefined;
    let stage: VaultPasskeyStage = 'dispatch';
    let result: T;
    try {
      result = await this.send<T>(op, payload, options, () => { stage = 'reply'; });
    } catch (error) {
      const code = error instanceof VaultSandboxError ? error.code : undefined;
      if (op !== 'setup' && op !== PASSKEY_ROTATE_CREATE_OP) {
        const flow = diagnosticFlowForSandboxOp(op);
        if (error instanceof VaultSandboxError && error.driftedDiagnostics?.length) {
          for (const entry of error.driftedDiagnostics) {
            reportVaultPasskeyUnlockFailure(code, { flow, diagnostics: entry });
          }
        } else {
          reportVaultPasskeyUnlockFailure(code, {
            flow,
            diagnostics: error instanceof VaultSandboxError ? error.diagnostics : undefined,
          });
        }
      }
      const openPairingFailed = openWindowPairingFailed(reserved, error);
      if (openPairingFailed) reserved?.close();
      if (op === 'setup' && code === 'setup_window_closed' && canRunDesktopVaultPasskey()) {
        reportVaultPasskeyHandoff('setup', 'present', code);
      } else if (recordVaultPasskeyOutcome(error, cancelMayBeFailure(op, error), openPairingFailed)) {
        const operation = op === 'setup' || op === 'unlock' ? op : op === 'seal' ? 'static_seal' : 'approval';
        if (op !== 'seal' || staticSeal) {
          reportVaultPasskeyHandoff(operation, stage, code);
        }
      }
      throw error;
    }
    recordVaultPasskeyOutcome(null);
    return result;
  }

  private async send<T>(
    op: VaultSandboxOp,
    payload: unknown,
    options: { timeoutMs?: number; interactive?: boolean; authorizationWindow?: string },
    onDispatch?: () => void,
  ): Promise<T> {
    const authorization = options.authorizationWindow ? authorizationWindows.get(options.authorizationWindow) : undefined;
    if (options.authorizationWindow && !authorization) {
      const stalled = stalledAuthorizationWindows.get(options.authorizationWindow);
      if (stalled) {
        stalledAuthorizationWindows.delete(options.authorizationWindow);
        throw stalled;
      }
      throw new VaultSandboxError('sandbox_reset', 'Sandbox authorization window is no longer available', true);
    }
    await this.readyPromise;
    this.assertLive();
    if (authorization) {
      await authorization.ready;
      const stalled = authorization.stalledError();
      if (stalled) {
        stalledAuthorizationWindows.delete(options.authorizationWindow!);
        throw stalled;
      }
      authorization.assertOpen();
      this.assertLive();
      if (authorizationWindows.get(options.authorizationWindow!) !== authorization) {
        throw new VaultSandboxError('sandbox_reset', 'Sandbox authorization was cancelled', true);
      }
    }
    const id = randomId();
    // Interactive ops expand the iframe before sending so the launcher card is visible before the
    // request reaches the sandbox. The final authorization is completed in a top-level window;
    // the optional surface evidence remains a compatibility field, never a security decision.
    // When the caller already opened that window, the sandbox needs no launcher card, so the
    // iframe stays collapsed until the sandbox asks for its slot with `ui.show`.
    let surface: VaultConfirmSurface | null = null;
    try {
      if (options.interactive) {
        this.interactiveRequests.add(id);
        if (!options.authorizationWindow) {
          this.setModalVisible(true);
          surface = await this.measureSurface();
        }
      }
    } catch (error) {
      this.interactiveRequests.delete(id);
      if (this.interactiveRequests.size === 0 && this.modalVisible) this.setModalVisible(false);
      throw error;
    }
    this.assertLive();
    const promise = new Promise<T>((resolve, reject) => {
      const timer = window.setTimeout(() => {
        this.pending.delete(id);
        this.interactiveRequests.delete(id);
        if (this.pending.size === 0 && this.modalVisible) this.setModalVisible(false);
        reject(new VaultSandboxError('sandbox_request_timeout', `Sandbox ${op} request timed out`, true));
      }, options.timeoutMs ?? DEFAULT_TIMEOUT_MS);
      this.pending.set(id, {
        resolve: (value) => resolve(value as T),
        reject,
        timer,
      });
    });
    try {
      this.target.postMessage(
        {
          channel: CHANNEL,
          version: VERSION,
          id,
          op,
          payload: payload ?? {},
          ...(surface ? { surface } : {}),
          ...(options.authorizationWindow ? { authorizationWindow: options.authorizationWindow } : {}),
        },
        VAULT_SANDBOX_ORIGIN,
      );
      onDispatch?.();
    } catch (error) {
      const pending = this.pending.get(id);
      if (pending) {
        window.clearTimeout(pending.timer);
        this.pending.delete(id);
        this.interactiveRequests.delete(id);
        if (this.pending.size === 0 && this.modalVisible) this.setModalVisible(false);
        pending.reject(error instanceof Error ? error : new Error('Sandbox message could not be sent'));
      }
    }
    const activeAuthorization = options.authorizationWindow ? authorizationWindows.get(options.authorizationWindow) : undefined;
    if (activeAuthorization) {
      const stopStall = activeAuthorization.onLoadStalled((stallError) => {
        const pending = this.pending.get(id);
        if (!pending || this.modalVisible) return;
        window.clearTimeout(pending.timer);
        this.pending.delete(id);
        this.interactiveRequests.delete(id);
        if (this.pending.size === 0 && this.modalVisible) this.setModalVisible(false);
        pending.reject(stallError);
      });
      promise.then(stopStall, stopStall);
      if (ENDS_WITH_ITS_WINDOW.has(op)) this.endWhenWindowCloses(id, activeAuthorization, promise);
    }
    return promise;
  }

  /** Ends request `id` as a closed window once its reserved window has closed and no answer came
   *  within the grace. An answer that arrives after that is dropped: nothing is forwarded. */
  private endWhenWindowCloses(id: string, authorization: ReservedWindow, settled: Promise<unknown>): void {
    let grace: number | null = null;
    const poll = window.setInterval(() => {
      if (grace !== null || !authorization.windowClosed()) return;
      grace = window.setTimeout(() => {
        const pending = this.pending.get(id);
        // The frame asked for its slot (`ui.show`): the sandbox is showing something or waiting on
        // the user there, so this step is not over and is never cut short.
        if (!pending || this.modalVisible) return;
        window.clearTimeout(pending.timer);
        this.pending.delete(id);
        this.interactiveRequests.delete(id);
        if (this.pending.size === 0 && this.modalVisible) this.setModalVisible(false);
        pending.reject(new VaultSandboxError('authorization_window_closed', 'The sandbox window closed before the step finished', true));
      }, WINDOW_CLOSED_GRACE_MS);
    }, WINDOW_CLOSED_POLL_MS);
    const stop = (): void => {
      window.clearInterval(poll);
      if (grace !== null) window.clearTimeout(grace);
    };
    settled.then(stop, stop);
  }

  status(wrapMeta?: string | null): Promise<VaultSandboxStatusResult> {
    return this.request<VaultSandboxStatusResult>('status', wrapMeta ? { wrapMeta } : {});
  }

  async setup(payload: {
    vaultUserHandle: string;
    displayName: string;
    existingProtectedVault: boolean;
    authzCreationOptions?: unknown;
    rootMetadata?: unknown;
  }): Promise<VaultSandboxSetupResult> {
    // Symmetric with unlock(): refresh the daemon policy and pass it so the first-ever unlocked
    // session (the setup ceremony) reflects a window/Strict change made after handshake but before
    // setup. The sandbox applies the passed policy on setup (protocol v2 §6.5).
    await refreshVaultSandboxPolicy();
    return this.request<VaultSandboxSetupResult>(
      'setup',
      {
        ...payload,
        policy: getVaultSandboxPolicy(),
        ...(canRunDesktopVaultPasskey() ? { registrationSurface: 'top-level' } : {}),
      },
      { timeoutMs: INTERACTIVE_TIMEOUT_MS },
    );
  }

  private async resolveUnlockUiContext(
    passkeyKeys: readonly VaultSandboxFailoverKeyInfo[] | undefined,
  ): Promise<SerializedUnlockUiContext | undefined> {
    const uiContext = serializeUnlockUiContext(passkeyKeys);
    if (!uiContext) return undefined;
    return (await this.supports(PASSKEY_ROTATE_RESOLVE_EXPIRED_OP)) ? uiContext : undefined;
  }

  async unlock(payload: {
    wrapMeta: string;
    preferredCredentialId?: string;
    passkeyKeys?: VaultSandboxFailoverKeyInfo[];
  }): Promise<VaultSandboxUnlockResult> {
    // Pull the freshest daemon policy and pass it (protocol v2 §6.5): a settings change made in
    // another tab only broadcasts a lock, not the new policy, and the handshake fetch is
    // best-effort, so the cached mirror alone can carry stale settings. The sandbox applies the
    // passed policy on unlock. Note this covers *explicit* unlocks; the sandbox's internal
    // auto-unlock (a protected op run while locked) still uses the policy pinned at handshake, so a
    // policy tightening like enabling Strict forces a fresh handshake (resetVaultSandboxClient) to
    // re-pin — see the settings dialog. Best-effort: a failed refresh fails closed (strict).
    await refreshVaultSandboxPolicy();
    const uiContext = await this.resolveUnlockUiContext(payload.passkeyKeys);
    const result = await this.request<VaultSandboxUnlockResult>(
      'unlock',
      {
        wrapMeta: payload.wrapMeta,
        policy: getVaultSandboxPolicy(),
        ...(payload.preferredCredentialId ? { preferredCredentialId: payload.preferredCredentialId } : {}),
        ...(uiContext ? { uiContext } : {}),
      },
      { timeoutMs: INTERACTIVE_TIMEOUT_MS },
    );
    return sanitizeDriftedFailoverResult(result);
  }

  lock(): Promise<{ ok?: boolean; state?: VaultSandboxState }> {
    return this.request<{ ok?: boolean; state?: VaultSandboxState }>('lock', {}, { timeoutMs: DEFAULT_TIMEOUT_MS });
  }

  async seal(
    payload:
      | { name: string; kind: 'static'; value: string; wrapMeta?: string | null }
      | { name: string; kind: 'keypair'; curve?: 'ed25519'; wrapMeta?: string | null },
  ): Promise<VaultSandboxSealResult> {
    // Static = parent-typed value handed in for sealing (the #842 concession). Keypair = generated
    // entirely inside the sandbox (generate-only, no input) returning ciphertext + public material.
    // A keypair is secp256k1 unless `curve` asks for an Ed25519 (Solana) key; the field is sent only
    // then, so a secp256k1 request is byte-for-byte what it always was.
    const solana = payload.kind === 'keypair' && payload.curve === 'ed25519';
    const wire =
      payload.kind === 'static'
        ? { name: payload.name, kind: 'static', inputMode: 'parent-value', value: payload.value, wrapMeta: payload.wrapMeta }
        : { name: payload.name, kind: 'keypair', ...(solana ? { curve: 'ed25519' } : {}), wrapMeta: payload.wrapMeta };
    const sealed = await this.request<VaultSandboxSealResult>('seal', wire, { timeoutMs: INTERACTIVE_TIMEOUT_MS }, payload.kind === 'static');
    return solana ? assertEd25519Record(sealed) : sealed;
  }

  /** Shows a protected value in the secure window. One record is the original shape; several (a
   *  whole secret's fields, from a build that lists them) go as `items` with the default field's label
   *  as display text, since the default record name is the secret's own name. */
  async reveal(
    payload:
      | {
          material: ProtectedUnlockMaterialLike;
          context: VaultSignedOperationContext;
          fieldType?: 'secret' | 'totp';
          passkeyKeys?: VaultSandboxFailoverKeyInfo[];
        }
      | {
          items: Array<{ material: ProtectedUnlockMaterialLike; context: VaultSignedOperationContext; fieldType?: 'secret' | 'totp' }>;
          defaultFieldLabel: string;
          passkeyKeys?: VaultSandboxFailoverKeyInfo[];
        },
    authorizationWindow?: string,
  ): Promise<{ completed: boolean } & VaultSandboxProtectedOpUnlockMeta> {
    const { passkeyKeys, ...rest } = payload;
    const uiContext = passkeyKeys?.length ? await this.resolveUnlockUiContext(passkeyKeys) : undefined;
    const result = await this.request<{ completed: boolean } & VaultSandboxProtectedOpUnlockMeta>(
      'reveal',
      { ...rest, ...(uiContext ? { uiContext } : {}) },
      {
        timeoutMs: INTERACTIVE_TIMEOUT_MS,
        interactive: true,
        authorizationWindow,
      },
    );
    return sanitizeDriftedFailoverResult(result);
  }

  async sign(payload: {
    material: ProtectedUnlockMaterialLike;
    scheme: VaultSandboxSignScheme;
    signingContext: VaultSandboxSigningContext;
    context: VaultSignedOperationContext;
    passkeyKeys?: VaultSandboxFailoverKeyInfo[];
  }, authorizationWindow?: string): Promise<SignatureResult & VaultSandboxProtectedOpUnlockMeta> {
    const { passkeyKeys, ...rest } = payload;
    const uiContext = passkeyKeys?.length ? await this.resolveUnlockUiContext(passkeyKeys) : undefined;
    const result = await this.request<SignatureResult & VaultSandboxProtectedOpUnlockMeta>(
      'sign',
      { ...rest, ...(uiContext ? { uiContext } : {}) },
      { timeoutMs: INTERACTIVE_TIMEOUT_MS, interactive: true, authorizationWindow },
    );
    return sanitizeDriftedFailoverResult(result);
  }

  /**
   * Batch DEK release: one confirm card lists every member, then the sandbox emits one HPKE blind
   * box per item (order matches `items`). Replaces v1 `releaseDEK`'s per-secret ceremony.
   */
  async approveRelease(
    payload: { items: ApproveReleaseItem[]; passkeyKeys?: VaultSandboxFailoverKeyInfo[] },
    authorizationWindow?: string,
  ): Promise<{ blindBoxes: BlindBox[] } & VaultSandboxProtectedOpUnlockMeta> {
    const { passkeyKeys, ...rest } = payload;
    const uiContext = passkeyKeys?.length ? await this.resolveUnlockUiContext(passkeyKeys) : undefined;
    const result = await this.request<{ blindBoxes: BlindBox[] } & VaultSandboxProtectedOpUnlockMeta>(
      'approveRelease',
      { ...rest, ...(uiContext ? { uiContext } : {}) },
      {
        timeoutMs: INTERACTIVE_TIMEOUT_MS,
        interactive: true,
        authorizationWindow,
      },
    );
    return sanitizeDriftedFailoverResult(result);
  }

  /** Whether the pinned build offers an optional operation (from its `ready` capabilities). */
  async supports(op: OptionalSandboxOp): Promise<boolean> {
    const ready = await this.readyPromise;
    return Array.isArray(ready.capabilities?.operations) && ready.capabilities.operations.includes(op);
  }

  /**
   * Turn ask-before-signing off (contract v1.1 §B): the sandbox shows the server's exact `context`
   * and returns a fresh WebAuthn assertion over it. Only when the pinned build lists the operation;
   * otherwise `policy_downgrade_unavailable`, with no other RPC tried instead. The answer must be
   * exactly `{challengeId, assertion}` for this context's challenge.
   */
  async authorizeSigningPolicyDowngrade(
    payload: { context: PolicyDowngradeContext },
    authorizationWindow?: string,
  ): Promise<PolicyDowngradeResult> {
    if (!(await this.supports(POLICY_DOWNGRADE_OP))) {
      throw new VaultSandboxError('policy_downgrade_unavailable', 'This sandbox build cannot authorize turning confirmation off');
    }
    const result = await this.request<unknown>(POLICY_DOWNGRADE_OP, { context: payload.context }, {
      timeoutMs: INTERACTIVE_TIMEOUT_MS,
      interactive: true,
      authorizationWindow,
    });
    const parsed = parsePolicyDowngradeResult(result, payload.context);
    if (!parsed) throw new VaultSandboxError('policy_result_invalid', 'Sandbox returned an unexpected policy authorization');
    return parsed;
  }

  /**
   * Standard-tier owner view & copy authorization: shows the minimal entry-name + passkey card in
   * the top-level sandbox window and returns a fresh WebAuthn assertion over the bound context.
   */
  async authorizeStandardReveal(
    payload: { context: StandardRevealContext },
    authorizationWindow?: string,
  ): Promise<StandardRevealResult> {
    if (!(await this.supports(STANDARD_REVEAL_OP))) {
      throw new VaultSandboxError('standard_reveal_unavailable', 'This sandbox build cannot authorize viewing Standard entries');
    }
    const result = await this.request<unknown>(STANDARD_REVEAL_OP, { context: payload.context }, {
      timeoutMs: INTERACTIVE_TIMEOUT_MS,
      interactive: true,
      authorizationWindow,
    });
    const parsed = parseStandardRevealResult(result, payload.context);
    if (!parsed) throw new VaultSandboxError('standard_reveal_result_invalid', 'Sandbox returned an unexpected reveal authorization');
    return parsed;
  }

  async supportsStandardUpgrade(): Promise<boolean> {
    for (const op of STANDARD_UPGRADE_OPS) {
      if (!(await this.supports(op))) return false;
    }
    return true;
  }

  async beginStandardUpgrade(): Promise<StandardUpgradeSessionBegin> {
    if (!(await this.supportsStandardUpgrade())) {
      throw new VaultSandboxError(
        'standard_upgrade_unavailable',
        'This sandbox build cannot move Standard secrets to Protected',
      );
    }
    const result = await this.request<unknown>(STANDARD_UPGRADE_BEGIN_OP, {});
    const parsed = parseStandardUpgradeSessionBegin(result);
    if (!parsed) {
      throw new VaultSandboxError('standard_upgrade_result_invalid', 'Sandbox returned an invalid upgrade session');
    }
    return parsed;
  }

  async authorizeStandardUpgrade(
    payload: { upgradeSessionId: string; context: StandardUpgradeContext; wrapMeta: string },
    authorizationWindow?: string,
  ): Promise<StandardUpgradeAuthorizeResult> {
    if (!(await this.supportsStandardUpgrade())) {
      throw new VaultSandboxError(
        'standard_upgrade_unavailable',
        'This sandbox build cannot move Standard secrets to Protected',
      );
    }
    const result = await this.request<unknown>(
      STANDARD_UPGRADE_AUTHORIZE_OP,
      {
        upgradeSessionId: payload.upgradeSessionId,
        context: payload.context,
        wrapMeta: payload.wrapMeta,
      },
      {
        timeoutMs: INTERACTIVE_TIMEOUT_MS,
        interactive: true,
        authorizationWindow,
      },
    );
    const parsed = parseStandardUpgradeAuthorizeResult(result, payload.context);
    if (!parsed) {
      throw new VaultSandboxError(
        'standard_upgrade_result_invalid',
        'Sandbox returned an unexpected upgrade authorization',
      );
    }
    return parsed;
  }

  async completeStandardUpgrade(payload: {
    upgradeSessionId: string;
    requestId: string;
    wrapMeta: string;
    items: StandardUpgradeBlindBoxItem[];
  }): Promise<StandardUpgradeCompleteResult> {
    if (!(await this.supportsStandardUpgrade())) {
      throw new VaultSandboxError(
        'standard_upgrade_unavailable',
        'This sandbox build cannot move Standard secrets to Protected',
      );
    }
    const result = await this.request<unknown>(STANDARD_UPGRADE_COMPLETE_OP, {
      upgradeSessionId: payload.upgradeSessionId,
      requestId: payload.requestId,
      wrapMeta: payload.wrapMeta,
      items: payload.items,
    });
    const parsed = parseStandardUpgradeCompleteResult(result, payload.items.length);
    if (!parsed) {
      throw new VaultSandboxError(
        'standard_upgrade_result_invalid',
        'Sandbox returned unexpected Protected envelopes',
      );
    }
    return parsed;
  }

  async cancelStandardUpgrade(upgradeSessionId?: string): Promise<void> {
    if (!(await this.supports(STANDARD_UPGRADE_CANCEL_OP))) return;
    await this.request<unknown>(
      STANDARD_UPGRADE_CANCEL_OP,
      upgradeSessionId ? { upgradeSessionId } : {},
    );
  }

  async supportsStandardUpgradeKey(): Promise<boolean> {
    for (const op of STANDARD_UPGRADE_KEY_OPS) {
      if (!(await this.supports(op))) return false;
    }
    return true;
  }

  async beginStandardUpgradeKey(): Promise<StandardUpgradeSessionBegin> {
    if (!(await this.supportsStandardUpgradeKey())) {
      throw new VaultSandboxError(
        'standard_upgrade_unavailable',
        'This sandbox build cannot move Standard signing keys to Protected',
      );
    }
    const result = await this.request<unknown>(STANDARD_UPGRADE_KEY_BEGIN_OP, {});
    const parsed = parseStandardUpgradeSessionBegin(result);
    if (!parsed) {
      throw new VaultSandboxError('standard_upgrade_result_invalid', 'Sandbox returned an invalid key upgrade session');
    }
    return parsed;
  }

  async authorizeStandardUpgradeKey(
    payload: { upgradeSessionId: string; context: StandardUpgradeKeyContext; wrapMeta: string },
    authorizationWindow?: string,
  ): Promise<StandardUpgradeAuthorizeResult> {
    if (!(await this.supportsStandardUpgradeKey())) {
      throw new VaultSandboxError(
        'standard_upgrade_unavailable',
        'This sandbox build cannot move Standard signing keys to Protected',
      );
    }
    const result = await this.request<unknown>(
      STANDARD_UPGRADE_KEY_AUTHORIZE_OP,
      {
        upgradeSessionId: payload.upgradeSessionId,
        context: payload.context,
        wrapMeta: payload.wrapMeta,
      },
      {
        timeoutMs: INTERACTIVE_TIMEOUT_MS,
        interactive: true,
        authorizationWindow,
      },
    );
    const parsed = parseStandardUpgradeAuthorizeResult(result, payload.context);
    if (!parsed) {
      throw new VaultSandboxError(
        'standard_upgrade_result_invalid',
        'Sandbox returned an unexpected key upgrade authorization',
      );
    }
    return parsed;
  }

  async completeStandardUpgradeKey(payload: {
    upgradeSessionId: string;
    requestId: string;
    wrapMeta: string;
    blindBox: BlindBox;
    expectedName: string;
    expectedMode: StandardUpgradeKeyMode;
  }): Promise<StandardUpgradeKeyCompleteResult> {
    if (!(await this.supportsStandardUpgradeKey())) {
      throw new VaultSandboxError(
        'standard_upgrade_unavailable',
        'This sandbox build cannot move Standard signing keys to Protected',
      );
    }
    const result = await this.request<unknown>(STANDARD_UPGRADE_KEY_COMPLETE_OP, {
      upgradeSessionId: payload.upgradeSessionId,
      requestId: payload.requestId,
      wrapMeta: payload.wrapMeta,
      blindBox: payload.blindBox,
    });
    const parsed = parseStandardUpgradeKeyCompleteResult(result, payload.expectedName, payload.expectedMode);
    if (!parsed) {
      throw new VaultSandboxError(
        'standard_upgrade_result_invalid',
        'Sandbox returned an unexpected Protected key envelope',
      );
    }
    return parsed;
  }

  async cancelStandardUpgradeKey(upgradeSessionId?: string): Promise<void> {
    if (!(await this.supports(STANDARD_UPGRADE_KEY_CANCEL_OP))) return;
    await this.request<unknown>(
      STANDARD_UPGRADE_KEY_CANCEL_OP,
      upgradeSessionId ? { upgradeSessionId } : {},
    );
  }

  async verifyStandardUpgradeKey(
    payload: { context: StandardUpgradeKeyVerifyContext; stagedEnvelope: StandardUpgradeSealedEnvelope },
    authorizationWindow?: string,
  ): Promise<StandardUpgradeKeyVerifyResult> {
    if (!(await this.supportsStandardUpgradeKey())) {
      throw new VaultSandboxError(
        'standard_upgrade_unavailable',
        'This sandbox build cannot verify Protected signing keys',
      );
    }
    const result = await this.request<unknown>(
      STANDARD_UPGRADE_KEY_VERIFY_OP,
      {
        context: payload.context,
        stagedEnvelope: payload.stagedEnvelope,
      },
      {
        timeoutMs: INTERACTIVE_TIMEOUT_MS,
        interactive: true,
        authorizationWindow,
      },
    );
    const parsed = parseStandardUpgradeKeyVerifyResult(result, payload.context);
    if (!parsed) {
      throw new VaultSandboxError(
        'standard_upgrade_result_invalid',
        'Sandbox returned unexpected key verification proofs',
      );
    }
    return parsed;
  }

  /**
   * Create or import a protected seed-phrase wallet (contract rev0.7 §4). The words, passphrase,
   * three-word check and account #0 review all happen in the sandbox window the caller opened from
   * its click; the payload is exactly `{name, mode, wrapMeta}` and the window's id travels in the
   * envelope only. The answer must be exactly the four-field result, or nothing is returned.
   */
  async sealHdWallet(
    payload: { name: string; mode: 'create' | 'import'; wrapMeta: string },
    authorizationWindow: string,
  ): Promise<ProtectedHdSealResult> {
    if (!(await this.supports(PROTECTED_HD_OP))) {
      throw new VaultSandboxError('protected_hd_unavailable', 'This sandbox build cannot create protected seed-phrase wallets');
    }
    const result = await this.request<unknown>(
      PROTECTED_HD_OP,
      { name: payload.name, mode: payload.mode, wrapMeta: payload.wrapMeta },
      { timeoutMs: PROTECTED_HD_TIMEOUT_MS, interactive: true, authorizationWindow },
    );
    const parsed = parseProtectedHdSealResult(result);
    if (!parsed) throw new VaultSandboxError('protected_hd_result_invalid', 'Sandbox returned an unexpected protected wallet result');
    return parsed;
  }

  async supportsPasskeyRotate(): Promise<boolean> {
    for (const op of PASSKEY_ROTATE_OPS) {
      if (!(await this.supports(op))) return false;
    }
    return true;
  }

  async supportsPasskeyRevoke(): Promise<boolean> {
    return (await this.supportsPasskeyRotate()) && (await this.supports(PASSKEY_ROTATE_REVOKE_OP));
  }

  async authorizePasskeyRotate(
    payload: {
      context: PasskeyRotateAuthorizeContext;
      wrapMeta: string;
      existingProviderId?: string | null;
      existingAaguid?: string | null;
      uiContext?: PasskeyRotateUiContext;
    },
    authorizationWindow?: string,
  ): Promise<PasskeyRotateAuthorizeResult> {
    if (!(await this.supportsPasskeyRotate())) {
      throw new VaultSandboxError('passkey_rotate_unavailable', 'This sandbox build cannot change the passkey');
    }
    const existingAaguid = normalizeExistingAaguid(payload.existingAaguid);
    const result = await this.request<unknown>(
      PASSKEY_ROTATE_AUTHORIZE_OP,
      {
        context: payload.context,
        wrapMeta: payload.wrapMeta,
        ...(payload.existingProviderId !== undefined ? { existingProviderId: payload.existingProviderId } : {}),
        ...(existingAaguid !== undefined ? { existingAaguid } : {}),
        ...(payload.uiContext !== undefined ? { uiContext: payload.uiContext } : {}),
      },
      { timeoutMs: INTERACTIVE_TIMEOUT_MS, interactive: true, authorizationWindow },
    );
    const parsed = parsePasskeyRotateAuthorizeResult(result, payload.context);
    if (!parsed) {
      throw new VaultSandboxError('passkey_rotate_result_invalid', 'Sandbox returned an unexpected passkey rotation authorization');
    }
    return parsed;
  }

  async createReplacementPasskey(
    payload: {
      rotationId: string;
      serverNonce: string;
      vaultUserHandle: string;
      authzRegistrationOptions: Record<string, unknown>;
      records?: PasskeyRotateRecordInput[];
      existingProviderId?: string | null;
      existingAaguid?: string | null;
      uiContext?: PasskeyRotateUiContext;
    },
    authorizationWindow?: string,
  ): Promise<PasskeyRotateCreateOrRevokeResult> {
    if (!(await this.supportsPasskeyRotate())) {
      throw new VaultSandboxError('passkey_rotate_unavailable', 'This sandbox build cannot change the passkey');
    }
    // NEVER forward any legacy-Apple or unverified-store override flag from the Avibe page: Step-2 retries,
    // store confirmations, and halfway revoke happen strictly inside the top-level sandbox window.
    const existingAaguid = normalizeExistingAaguid(payload.existingAaguid);
    const result = await this.request<unknown>(
      PASSKEY_ROTATE_CREATE_OP,
      {
        rotationId: payload.rotationId,
        serverNonce: payload.serverNonce,
        vaultUserHandle: payload.vaultUserHandle,
        authzRegistrationOptions: payload.authzRegistrationOptions,
        ...(payload.records !== undefined ? { records: payload.records } : {}),
        ...(payload.existingProviderId !== undefined ? { existingProviderId: payload.existingProviderId } : {}),
        ...(existingAaguid !== undefined ? { existingAaguid } : {}),
        ...(payload.uiContext !== undefined ? { uiContext: payload.uiContext } : {}),
      },
      { timeoutMs: INTERACTIVE_TIMEOUT_MS, interactive: true, authorizationWindow },
    );
    const parsed = parsePasskeyRotateCreateOrRevokeResult(result, payload.rotationId);
    if (!parsed) {
      throw new VaultSandboxError('passkey_rotate_result_invalid', 'Sandbox returned an unexpected replacement passkey');
    }
    return parsed;
  }

  async verifyReplacementPasskey(
    payload: {
      context: PasskeyRotateVerifyContext;
      stagedNewWrapMeta: string;
      sampleRecord: PasskeyRotateSampleRecord | null;
      uiContext?: PasskeyRotateUiContext;
    },
    authorizationWindow?: string,
  ): Promise<PasskeyRotateVerifyResult> {
    if (!(await this.supportsPasskeyRotate())) {
      throw new VaultSandboxError('passkey_rotate_unavailable', 'This sandbox build cannot change the passkey');
    }
    const result = await this.request<unknown>(
      PASSKEY_ROTATE_VERIFY_OP,
      {
        context: payload.context,
        stagedNewWrapMeta: payload.stagedNewWrapMeta,
        sampleRecord: payload.sampleRecord,
        ...(payload.uiContext !== undefined ? { uiContext: payload.uiContext } : {}),
      },
      { timeoutMs: INTERACTIVE_TIMEOUT_MS, interactive: true, authorizationWindow },
    );
    const parsed = parsePasskeyRotateVerifyResult(result, payload.context);
    if (!parsed) {
      throw new VaultSandboxError('passkey_rotate_result_invalid', 'Sandbox returned an unexpected passkey verification proof');
    }
    return parsed;
  }

  async revokePasskeyRotate(payload: {
    rotationId: string;
    records: PasskeyRotateRecordInput[];
    sampleRecord?: PasskeyRotateRevokeSampleRecord | null;
    vaultUserHandle?: string;
  }): Promise<PasskeyRotateRevokeResult> {
    if (!(await this.supportsPasskeyRevoke())) {
      throw new VaultSandboxError('passkey_rotate_unavailable', 'This sandbox build cannot revoke a passkey');
    }
    const result = await this.request<unknown>(
      PASSKEY_ROTATE_REVOKE_OP,
      {
        rotationId: payload.rotationId,
        records: payload.records,
        ...(payload.sampleRecord !== undefined ? { sampleRecord: payload.sampleRecord } : {}),
        ...(payload.vaultUserHandle !== undefined ? { vaultUserHandle: payload.vaultUserHandle } : {}),
      },
      { timeoutMs: INTERACTIVE_TIMEOUT_MS },
    );
    const parsed = parsePasskeyRotateRevokeResult(result, payload.rotationId);
    if (!parsed) {
      throw new VaultSandboxError('passkey_rotate_result_invalid', 'Sandbox returned an unexpected passkey revocation payload');
    }
    return parsed;
  }

  async resolvePasskeyRotateExpired(payload: {
    outcome: PasskeyRotateExpiredOutcome;
    flow: PasskeyRotateExpiredFlow;
  }): Promise<void> {
    if (!(await this.supports(PASSKEY_ROTATE_RESOLVE_EXPIRED_OP))) return;
    // Exact 2-key payload required by vault-sandbox#72 (`outcome` and `flow` only).
    await this.request<unknown>(PASSKEY_ROTATE_RESOLVE_EXPIRED_OP, {
      outcome: payload.outcome,
      flow: payload.flow,
    });
  }

  async cancelPasskeyRotate(): Promise<void> {
    if (!(await this.supports(PASSKEY_ROTATE_CANCEL_OP))) return;
    await this.request<unknown>(PASSKEY_ROTATE_CANCEL_OP, {});
  }

  /**
   * Tear down this client: stop listening, collapse the modal, drop the iframe, and fail any
   * in-flight request. Used by resetVaultSandboxClient() to force a fresh handshake (e.g. after a
   * policy tightening) — the sandbox pins its enforced policy at handshake, so a new client is how
   * a Strict change reaches the internal auto-unlock path immediately.
   */
  destroy(): void {
    if (this.destroyed) return;
    this.destroyed = true;
    clients.delete(this);
    this.unregisterAppearanceSink?.();
    this.unregisterAppearanceSink = null;
    this.cancelReady?.();
    window.removeEventListener('message', this.handleMessage);
    for (const [, pending] of this.pending) {
      window.clearTimeout(pending.timer);
      pending.reject(new VaultSandboxError('sandbox_reset', 'Sandbox client was reset', true));
    }
    this.pending.clear();
    this.interactiveRequests.clear();
    this.setModalVisible(false);
    this.iframe.remove();
  }
}

type ProtectedUnlockMaterialLike = {
  name: string;
  kind?: string | null;
  envelope: ProtectedRecordEnvelope;
};

export async function getVaultSandboxClient(): Promise<VaultSandboxClient> {
  assertVaultEntryAvailable();
  if (!singleton) {
    const pending: Promise<VaultSandboxClient> = VaultSandboxClient.create().catch((err) => {
      // Only clear the globals if they still refer to THIS attempt. A reset may have already
      // replaced `singleton` with a newer create and `activeClient` with a live client; clearing
      // them here unconditionally would orphan that client's iframe (leaving its session state
      // behind while a fresh client is built on the next call). create() already destroyed its own
      // client on the reset-throw path, so there's nothing else to clean up here.
      if (singleton === pending) {
        singleton = null;
        activeClient = null;
      }
      throw err;
    });
    singleton = pending;
  }
  return singleton;
}

/**
 * Discard the current sandbox client so the next {@link getVaultSandboxClient} builds a fresh one
 * and re-handshakes. The sandbox pins its enforced session policy at the first handshake, so this
 * is how a policy tightening (enabling Strict) takes effect immediately on *every* path — including
 * the sandbox's internal auto-unlock — rather than only on the next explicit unlock. The caller is
 * responsible for reflecting the resulting locked state in the parent (see the settings dialog).
 */
export function resetVaultSandboxClient(): void {
  // Advance the generation first so any in-flight create() discards itself on completion.
  clientGeneration += 1;
  generationController.abort();
  generationController = new AbortController();
  singleton = null;
  activeClient = null;
  for (const client of [...clients]) client.destroy();
  for (const handle of [...authorizationWindows.values()]) handle.close();
  stalledAuthorizationWindows.clear();
}

export function getActiveVaultSandboxClient(): VaultSandboxClient | null {
  return activeClient;
}
