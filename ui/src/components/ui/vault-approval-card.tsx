import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { AlertTriangle, Check, ChevronDown, ChevronRight, Clock, Copy, ExternalLink, Globe, Info, KeyRound, Link2, Loader2, LockKeyhole, PenTool, Puzzle, RefreshCw, ShieldCheck, Tag, Trash2, Wallet } from 'lucide-react';
import { useTranslation } from 'react-i18next';
import { errorMessage } from '@/lib/errorMessage';
import { vaultErrorMessage } from '@/lib/vaultErrors';

import {
  useApi,
  type SigningAddresses,
  type VaultHdAccount,
  type BitcoinAddressType,
  type VaultAgentBindingsBatchResult,
  type VaultGrantDuration,
  type VaultRequest,
  type VaultSignedOperationContext,
  type VaultSourceSelector,
} from '@/context/ApiContext';
import { useInstanceAuthorization } from '@/context/InstanceAuthorizationContext';
import { partitionTags } from '@/lib/vaultTags';
import { useProtectedVault, useVaultSandboxWarm, type ProtectedUnlockMaterial } from '@/lib/useProtectedVault';
import { isVaultPasskeyFallback, openVaultsInBrowser, useVaultPasskeyHandoff, useVaultPasskeyPrfFallback } from '@/lib/vaultBrowserHandoff';
import { vaultEntryIssue } from '@/lib/vaultEntry';
import { VaultEntryNotice } from './vault-entry-notice';
import { setCachedProtectedPasskeyKeys } from '@/lib/vaultPasskeys';
import { vaultApprovalNeedsPasskey } from '@/lib/vaultRequestPlacement';
import { vaultHasNamedFieldShape, vaultFieldNames, vaultRecordName } from '@/lib/vaultFields';
import { onePasswordMemberOrigin } from '@/lib/vaultOnePassword';
import { usePreparedRequest } from '@/lib/usePreparedRequest';
import { openVaultAuthorizationWindow, type VaultSandboxSignScheme } from '@/lib/vaultSandboxClient';
import { SigningAddressList } from './signing-address-list';
import { type BlindBox, type SignatureResult } from '@/lib/vaultCrypto';
import { cn, copyTextToClipboard } from '@/lib/utils';
import { isAvaultAuthorizationRequired } from '@/lib/useAvaultAuthorization';
import { AvaultAuthorizationNotice } from './avault-authorization-notice';
import { Badge } from './badge';
import { useAccountName } from '@/lib/vaultHdAccounts';
import { isHdWalletBlocked } from '@/lib/vaultHdQuarantine';
import { AccountIndex } from './vault-hd-account-index';
import { Button } from './button';
import { ConfirmDialog } from './confirm-dialog';
import { SegmentedRadio } from './segmented';
import { Switch } from './switch';
import { vaultRequestSessionDisplay } from './vault-request-session';
import { VaultRequestSessionLink } from './vault-request-session-link';

/** The four approver-chosen grant-duration options (protocol v2 §7.1), as SegmentedRadio ids. */
type GrantDurationChoice = 'one-time' | '300' | '1800' | '3600';

// A remembered value that is no longer offered (such as the retired 15 minutes) reads as 5 minutes.
function grantChoiceFromLastTtl(value: VaultGrantDuration | undefined): GrantDurationChoice {
  if (value === 'one-time') return 'one-time';
  if (value === 1800) return '1800';
  if (value === 3600) return '3600';
  return '300';
}

function grantDurationApiValue(choice: GrantDurationChoice): VaultGrantDuration {
  return choice === 'one-time' ? 'one-time' : Number(choice);
}

/**
 * The fixed protected grant the daemon attaches to an access request's card. In the
 * grant-id model there is exactly one: the protected set covered by the request's
 * selector. `grant_id` is the avault runtime scope and the DEK blind-box AAD binding.
 */
type GrantOption = {
  grant_id: string;
  default_ttl_seconds?: number;
  default_grant_duration?: VaultGrantDuration;
  session_binding_default?: boolean;
  /** The grant is consumed after a single delivery — the agent never gets a timed window. */
  one_shot?: boolean;
  member_count?: number;
  member_snapshot?: string[];
  member_fields?: Array<{
    name: string;
    default_field: string | null;
    fields: string[];
    onepassword?: { title?: string; vault_title?: string } | null;
  }>;
  source_selector?: VaultSourceSelector;
  /** Hydrated for UI audience: the protected members of this set to DEK-release. */
  unlock_material?: ProtectedUnlockMaterial[];
};

type ApprovalCard = {
  card_type?: string;
  request_type?: 'access' | 'sign' | 'delete';
  secret_name?: string;
  secret_names?: string[];
  protected_secret_names?: string[];
  kind?: string;
  protection?: string | null;
  description?: string | null;
  tags?: string[];
  reason?: string | null;
  command?: string | string[] | null;
  default_field?: string;
  fields?: string[];
  fields_state?: 'corrupt';
  egress?: string | null;
  session_id?: string | null;
  purpose?: string | null;
  /** How the protected set was selected: explicit env names vs tags/skills. */
  source_selector?: VaultSourceSelector;
  default_ttl_seconds?: number;
  /** The fixed protected grant. */
  grant_options?: GrantOption[];
  /** The whole request is one-shot (a single delivery, no timed window). */
  one_shot?: boolean;
  /** Hydrated for UI audience when the requested secret is protected. */
  secret_unlock_material?: ProtectedUnlockMaterial | null;
};

export type ApprovalOutcome = { kind: 'approved' | 'denied'; requestType: 'access' | 'sign' | 'delete' };

/** The receive address(es) a signature scheme produces, for the sign card's "Signing as" row.
 * ui/design: vault/signing/keypath, vault/signing/raw
 */
/** An HD approval's account snapshot. A Bitcoin request also names the type it signs as and that
 *  type's address and path (docs/plans/vault-bitcoin-address-types.md); older cards are Taproot. */
type HdApprovalAccount = VaultHdAccount & {
  bitcoin_address_type?: BitcoinAddressType;
  bitcoin_address?: string;
  bitcoin_path?: string;
};

/** The one Bitcoin address an HD request signs as: the selected type's, never Taproot's by default
 *  when another type was asked for. */
const BTC_TYPE_LABEL = { p2tr: 'vaults.addresses.typeTaproot', p2wpkh: 'vaults.addresses.typeSegwit', p2pkh: 'vaults.addresses.typeLegacy' } as const;

const hdBitcoinSigningAddress = (account: HdApprovalAccount): SigningAddresses => {
  const type = account.bitcoin_address_type ?? 'p2tr';
  const address = account.bitcoin_address ?? (type === 'p2tr' ? account.btc_taproot : undefined);
  if (!address) return {};
  return type === 'p2wpkh' ? { btc_segwit: address } : type === 'p2pkh' ? { btc_legacy: address } : { btc_taproot: address };
};

/** A protected Bitcoin request's input, read from its persisted context, which the daemon validated
 *  when the request was made: the script type it spends and the network the requester named. The
 *  amount, recipients and fee are decoded and checked only in the secure window, never shown here.
 *  Anything that is not exactly one of the three typed contexts shows nothing. */
const BTC_INPUT_CONTEXTS = {
  'bitcoin-p2pkh-v1': { type: 'p2pkh', code: 'P2PKH' },
  'bitcoin-p2wpkh-v1': { type: 'p2wpkh', code: 'P2WPKH' },
  'bitcoin-taproot-keypath-v1': { type: 'p2tr', code: null },
} as const;
const BTC_NETWORKS = new Set(['bitcoin', 'testnet', 'signet', 'regtest']);

const MESSAGE_CONTEXTS = new Set(['eip-191-personal-sign-v1', 'bitcoin-message-v1', 'solana-offchain-message-v1']);

/** What a Protected key is asked to sign when it is no transaction or typed order this card knows: content the
 *  secure window will show, or only a digest. An EIP-712 order that came without its fields is a digest too. */
function protectedSignContent(context: unknown): { content: string } | 'digest' | null {
  if (typeof context !== 'object' || context === null) return null;
  const { kind, contentHex, messageHex } = context as Record<string, unknown>;
  if (kind === 'raw-digest-v1') return 'digest';
  if (kind === 'arbitrary-content-v1' && typeof contentHex === 'string') {
    return contentHex.length === 132 && contentHex.startsWith('1901') ? 'digest' : { content: contentHex };
  }
  return typeof kind === 'string' && MESSAGE_CONTEXTS.has(kind) && typeof messageHex === 'string' ? { content: messageHex } : null;
}

function protectedBitcoinInput(context: unknown): { type: BitcoinAddressType; code: string | null; network: string } | null {
  if (typeof context !== 'object' || context === null || Array.isArray(context)) return null;
  const { kind, addressType, network } = context as Record<string, unknown>;
  if (typeof kind !== 'string' || !Object.hasOwn(BTC_INPUT_CONTEXTS, kind)) return null;
  const input = BTC_INPUT_CONTEXTS[kind as keyof typeof BTC_INPUT_CONTEXTS];
  // The typed ECDSA contexts name their type twice; both must agree. Taproot's names it by kind alone.
  if (input.code !== null ? addressType !== input.type : addressType !== undefined) return null;
  if (typeof network !== 'string' || !BTC_NETWORKS.has(network)) return null;
  return { type: input.type, code: input.code, network };
}

function hdSigningPath(account: HdApprovalAccount | null, chain: 'evm' | 'bitcoin' | 'solana', type: BitcoinAddressType | undefined): string | undefined {
  if (!account) return undefined;
  if (chain !== 'bitcoin') return account.paths?.[chain];
  if (account.bitcoin_path) return account.bitcoin_path;
  return (type ?? 'p2tr') === 'p2tr' ? account.paths?.bitcoin : undefined;
}

/** Whether a protected request's persisted derivation and its signed release name the same account:
 *  both absent (an ordinary key), or the same chain, account and (Bitcoin only) type. */
function sameProtectedDerivation(
  persisted: { chain: string; account: number; address_type?: string } | undefined,
  released: unknown,
): boolean {
  if (!persisted) return released === undefined;
  if (typeof released !== 'object' || released === null) return false;
  const signed = released as Record<string, unknown>;
  const keys = persisted.address_type === undefined ? ['account', 'chain'] : ['account', 'address_type', 'chain'];
  return Object.keys(signed).sort().join() === keys.join()
    && signed.chain === persisted.chain && signed.account === persisted.account
    && (persisted.address_type === undefined || signed.address_type === persisted.address_type);
}

function addressesForScheme(
  scheme: string | undefined,
  addresses: SigningAddresses | null,
  protectedKey: boolean,
): SigningAddresses {
  if (!addresses) return {};
  // An Ed25519 key is a Solana identity only; it has no EVM or Bitcoin address.
  if (scheme === 'ed25519') return { solana: addresses.solana };
  // Stored Bitcoin addresses use the mainnet HRP. The trusted sandbox alone
  // derives the full address for the requester's selected network.
  if (protectedKey) return scheme === 'ecdsa-secp256k1-recoverable' ? { eth: addresses.eth } : {};
  if (scheme === 'schnorr-secp256k1-bip341-keypath') return { btc_taproot: addresses.btc_taproot };
  if (scheme === 'schnorr-secp256k1-bip340') return {};
  if (scheme === 'ecdsa-secp256k1-der') return { btc_segwit: addresses.btc_segwit, btc_legacy: addresses.btc_legacy };
  // ecdsa-secp256k1-recoverable (Ethereum) and the default.
  return { eth: addresses.eth };
}

// The approval click opens the sandbox authorization window, which gets its request in time only if
// nothing it needs waits on the daemon after the click (`usePreparedRequest`): the signed
// agent-delivery contexts are issued while the card is open, the approve button waits for them and
// for the sandbox client, and the click claims them. The batch endpoint keeps just its latest issue
// for a request.
type BindingsKey = { requestId: string; duration: VaultGrantDuration };
const PREPARED_BINDINGS = { maxAgeMs: 20_000, refreshMs: 15_000, latestOnly: true };
const bindingsIssued = (reply: VaultAgentBindingsBatchResult) => reply.ok;

// ui/design: vault/approval/access, vault/approval/sign: a borderless detail list (no inner card) with sentence-case
// muted row labels at a fixed width and the value flowing to fill.
const ROW = 'flex items-start gap-2.5 text-sm';
const ROW_LABEL = 'w-[74px] shrink-0 pt-0.5 text-[12px] text-muted';

// A name a person or an Agent wrote can be any length: it breaks onto more lines, never cut or past the edge.
const WRITTEN_NAME = 'min-w-0 [overflow-wrap:anywhere] font-mono text-[13px] font-semibold';
const WRITTEN_TAG = 'max-w-full whitespace-normal [overflow-wrap:anywhere]';
const WRITTEN_CHIP = `${WRITTEN_TAG} font-mono`;

/** One labeled row of the approval's detail list. The label is our own short word, never a written name. */
export const DetailRow: React.FC<{ label: string; children: React.ReactNode }> = ({ label, children }) => (
  <div className={ROW}>
    <span className={ROW_LABEL}>{label}</span>
    <div className="flex min-w-0 flex-1 flex-wrap items-center gap-1.5">{children}</div>
  </div>
);

/** The addresses a sign request signs as; never opens custody. */
function VaultSigningIdentity({ scheme, addresses, protectedKey }: {
  scheme?: string;
  addresses: SigningAddresses | null;
  protectedKey: boolean;
}) {
  const { t } = useTranslation();
  const shown = addressesForScheme(scheme, addresses, protectedKey);
  // A protected card says where the key stays once, in its bottom note, not here as well.
  return Object.values(shown).some(Boolean) ? (
    <DetailRow label={t('vaults.approval.signingAs')}><SigningAddressList addresses={shown} /></DetailRow>
  ) : null;
}

/**
 * What an `ed25519` request signs: the exact message bytes (ui/design: vault/solana/approval,
 * vault/solana/approval-details). The row says how long the message is, where a digest scheme shows
 * its hash; the bytes are never that summary, however long the message is. One Details section
 * holds everything in full: the whole address, which its row cuts short where the dialog is narrow,
 * and every byte. Copy takes the whole message whether or not Details is open. An empty message is
 * a valid one, with no bytes to show.
 */
const SignMessage: React.FC<{ messageHex: string; scheme: string; address?: string }> = ({ messageHex, scheme, address }) => {
  const { t } = useTranslation();
  const [copied, setCopied] = useState(false);
  const [open, setOpen] = useState(false);
  const bytes = Math.floor(messageHex.length / 2);
  const Chevron = open ? ChevronDown : ChevronRight;
  const whole = 'min-w-0 break-all rounded-md bg-surface px-2 py-1.5 font-mono text-[11.5px] leading-relaxed text-foreground';
  return (
    <>
      <DetailRow label={t('vaults.approval.message')}>
        <span className="text-[13px] text-foreground">
          {bytes > 0 ? t('vaults.approval.messageBytes', { count: bytes }) : t('vaults.approval.emptyMessage')}
        </span>
        {bytes > 0 ? (
          <button
            type="button"
            onClick={() => {
              void copyTextToClipboard(messageHex).then((ok) => {
                if (!ok) return;
                setCopied(true);
                window.setTimeout(() => setCopied(false), 1500);
              });
            }}
            aria-label={t('vaults.approval.copyMessage')}
            className="shrink-0 text-muted transition-colors hover:text-foreground"
          >
            {copied ? <Check className="size-3.5 text-mint-ink" /> : <Copy className="size-3.5" />}
          </button>
        ) : null}
        <Badge variant="secondary">{scheme}</Badge>
      </DetailRow>
      {address || bytes > 0 ? (
        <div className="flex min-w-0 flex-col rounded-lg bg-surface-2">
          <button
            type="button"
            aria-expanded={open}
            onClick={() => setOpen((value) => !value)}
            className="flex items-center gap-1.5 px-3 py-2.5 text-left"
          >
            <Chevron className="size-3.5 text-muted" />
            <span className="flex-1 text-xs font-semibold text-foreground">{t('vaults.approval.details')}</span>
          </button>
          {open ? (
            <div className="flex min-w-0 flex-col gap-1.5 px-3 pb-3">
              {address ? (
                <>
                  <span className="text-xs text-muted">{t('vaults.approval.detailsAddress')}</span>
                  <code className={whole}>{address}</code>
                </>
              ) : null}
              {bytes > 0 ? (
                <>
                  <span className={cn('text-xs text-muted', address && 'mt-1')}>{t('vaults.approval.detailsMessage')}</span>
                  <code className={cn(whole, 'max-h-40 overflow-y-auto')}>{messageHex}</code>
                </>
              ) : null}
            </div>
          ) : null}
        </div>
      ) : null}
    </>
  );
};

/** Content a Protected key signs (ui/design: vault/sign-any/*): how long it is, and that this press does not sign yet.
 *  It never says what the content is: the secure window alone reads it, so the two can never disagree. */
const SignProtectedContent: React.FC<{ contentHex: string; scheme?: string; windowNext: boolean }> = ({ contentHex, scheme, windowNext }) => {
  const { t } = useTranslation();
  const [copied, setCopied] = useState(false);
  const bytes = Math.floor(contentHex.length / 2);
  return (
    <DetailRow label={t('vaults.approval.message')}>
      <span className="text-[13px] text-foreground">
        {bytes > 0 ? t('vaults.approval.messageBytes', { count: bytes }) : t('vaults.approval.emptyMessage')}
      </span>
      {bytes > 0 ? (
        <button
          type="button"
          onClick={() => {
            void copyTextToClipboard(contentHex).then((ok) => {
              if (!ok) return;
              setCopied(true);
              window.setTimeout(() => setCopied(false), 1500);
            });
          }}
          aria-label={t('vaults.approval.copyMessage')}
          className="shrink-0 text-muted transition-colors hover:text-foreground"
        >
          {copied ? <Check className="size-3.5 text-mint-ink" /> : <Copy className="size-3.5" />}
        </button>
      ) : null}
      {scheme ? <Badge variant="secondary">{scheme}</Badge> : null}
      {windowNext ? <span className="w-full text-[12px] leading-snug text-muted">{t('vaults.approval.contentReviewInWindow')}</span> : null}
    </DetailRow>
  );
};

function formatFallbackInjectCommand(delivery: { mode?: string; path?: string; format?: string }): string | null {
  if (delivery.mode !== 'inject' || typeof delivery.path !== 'string' || !delivery.path.trim()) {
    return null;
  }
  const fmt = typeof delivery.format === 'string' && delivery.format.trim() ? ` (${delivery.format.trim()})` : '';
  return `inject${fmt} -> ${delivery.path.trim()}`;
}

function formatFallbackFetchEgress(delivery: { mode?: string; host?: string; method?: string }): string | null {
  if (delivery.mode !== 'fetch' || typeof delivery.host !== 'string' || !delivery.host.trim()) {
    return null;
  }
  const method = typeof delivery.method === 'string' && delivery.method.trim()
    ? delivery.method.trim().toUpperCase()
    : 'GET';
  return `${method} ${delivery.host.trim()}`;
}

/** In place of a card whose request no longer waits: nothing here can be approved or refused any more. */
export function VaultRequestEnded({ onClose }: { onClose: () => void }) {
  const { t } = useTranslation();
  return (
    <div className="flex flex-col gap-3">
      <p role="status" className="mr-6 text-sm text-foreground">{t('vaults.requests.deviceOpenNotPending')}</p>
      <div className="flex justify-end">
        <Button type="button" variant="ghost" onClick={onClose}>{t('vaults.approval.close')}</Button>
      </div>
    </div>
  );
}

/**
 * Full approval surface for a single pending vault request (access or sign), rendering
 * the daemon's approval card (ui/design: vault/approval/*). Standard and protected tiers are
 * both handled here, upholding the cardinal invariant: protected secrets are unlocked,
 * signed, or DEK-released entirely in the browser, and only public material (a signature
 * or an avault-bound DEK blind box) is ever submitted to the daemon.
 */
export const VaultApprovalCard: React.FC<{
  request: VaultRequest;
  /** Answered on another device, withdrawn or expired while this card stood open. */
  ended?: boolean;
  onResolved: (outcome: ApprovalOutcome) => void;
  onCancel: () => void;
}> = ({ request, ended = false, onResolved, onCancel }) => {
  const { t, i18n } = useTranslation();
  const api = useApi();
  const vault = useProtectedVault();
  const { capabilities } = useInstanceAuthorization();

  // The request is passed in already hydrated by the UI-audience inbox list
  // (`getVaultRequests`, #708), so `card.secret_unlock_material` /
  // `grant_options[].unlock_material` are present for protected requests. No fetch or
  // loading state is needed here — the single-request GET is agent-audience (value-free).
  const card = (request.card ?? null) as ApprovalCard | null;
  const requestSession = vaultRequestSessionDisplay(request);
  const delivery = (request.delivery ?? {}) as {
    digest?: string;
    // `ed25519` requests carry the exact message bytes as hex instead of a digest.
    message_hex?: string;
    scheme?: string;
    signing_context?: Record<string, unknown>;
    signingContext?: Record<string, unknown>;
    // The daemon-signed sign context (protocol v2 §6.2); the sandbox renders + verifies it.
    operation_context?: VaultSignedOperationContext;
    /** A seed-phrase wallet's chain and account, chosen when the Agent asked (server-created). */
    /** `address_type`: a Bitcoin request's script type, as the Agent asked; absent on older requests (Taproot). */
    derivation?: { chain: 'evm' | 'bitcoin' | 'solana'; account: number; address_type?: BitcoinAddressType };
    field?: string;
    reason?: string;
    mode?: string;
    host?: string;
    method?: string;
    path?: string;
    format?: string;
  };
  // A seed-phrase wallet's request carries the account as it was when the Agent asked: the card
  // shows that snapshot, never the wallet's current row (docs/plans/vault-hd-wallets.md).
  const hdAccount = (card as { account?: HdApprovalAccount } | null)?.account ?? null;
  const hdDerivation = (card as { derivation?: { chain: 'evm' | 'bitcoin' | 'solana'; account: number } } | null)?.derivation
    ?? delivery.derivation ?? null;
  const accountName = useAccountName();
  const isSign = (card?.request_type ?? request.request_type) === 'sign';
  // What this request signs: the exact message for `ed25519` (it may be empty), else a digest.
  const signsMessage = delivery.scheme === 'ed25519';
  const signInput = signsMessage ? delivery.message_hex : delivery.digest || undefined;
  const isDelete = (card?.request_type ?? request.request_type) === 'delete';
  const isTotp = !isSign && !isDelete && card?.purpose === 'totp';
  const totpField = isTotp
    ? (delivery.field
      || (Array.isArray(card?.source_selector?.env) && card.source_selector.env[0]?.includes('.')
        ? card.source_selector.env[0].split('.')[1]
        : undefined))
    : undefined;
  const rawReason = typeof card?.reason === 'string'
    ? card.reason
    : typeof delivery.reason === 'string'
      ? delivery.reason
      : '';
  const requestReason = rawReason.trim() || null;
  let requestCommand: string | null = null;
  if (typeof card?.command === 'string') {
    const trimmed = card.command.trim();
    if (trimmed) requestCommand = trimmed;
  } else if (Array.isArray(card?.command)) {
    const joined = card.command.map((part) => String(part ?? '').trim()).filter(Boolean).join(' ');
    if (joined) requestCommand = joined;
  }
  if (!requestCommand && !isSign && !isDelete) {
    requestCommand = formatFallbackInjectCommand(delivery);
  }
  const rawEgress = typeof card?.egress === 'string' ? card.egress.trim() : '';
  const requestEgress = rawEgress || (!isSign && !isDelete ? formatFallbackFetchEgress(delivery) : null);
  const showNoReasonNotice = !isDelete && !isSign && !requestReason && !requestCommand && !requestEgress;
  const isKeypair = card?.kind === 'keypair';

  // A grant covers a fixed protected set — there is no scope picker.
  const grantOptions = useMemo(() => card?.grant_options ?? [], [card]);
  const option = useMemo(() => grantOptions[0], [grantOptions]);
  // A one-shot request is consumed after a single delivery — the agent never gets a timed window,
  // so the duration control is forced to and locked on "one-time" (showing 5 min to 1 hour would promise
  // a window the agent won't receive).
  const isOneShot = Boolean(option?.one_shot || card?.one_shot);
  const materials = useMemo(() => option?.unlock_material ?? [], [option]);
  const memberNames = useMemo(() => {
    if (isSign) return card?.secret_name ? [card.secret_name] : [];
    return option?.member_snapshot?.length ? option.member_snapshot : (card?.secret_names ?? (card?.secret_name ? [card.secret_name] : []));
  }, [card, isSign, option]);
  const totpTargetLabel = isTotp && totpField
    ? vaultRecordName(memberNames[0] ?? card?.secret_name ?? '', totpField, '')
    : null;
  // Protected secret names to be granted (design: "show the protected secret names covered").
  const namedDeleteFields = useMemo(() => {
    if (!isDelete || !card) return [];
    return vaultHasNamedFieldShape(card) ? vaultFieldNames(card) : [];
  }, [card, isDelete]);
  const protectedNames = useMemo(() => {
    const materialNames = [...new Set(materials.map((m) => m.name.split('.')[0]))];
    return materialNames.length ? materialNames : (card?.protected_secret_names ?? []);
  }, [card, materials]);
  const isProtected = isSign ? card?.protection === 'protected' : protectedNames.length > 0 || card?.protection === 'protected';
  const source = useMemo<VaultSourceSelector>(() => card?.source_selector ?? option?.source_selector ?? {}, [card, option]);
  const sourceChips = useMemo(() => {
    const chips: Array<{ key: string; label: string; icon: typeof KeyRound; mono?: boolean }> = [];
    for (const env of source.env ?? []) chips.push({ key: `env:${env}`, label: env, icon: KeyRound, mono: true });
    for (const envFrom of source.env_from ?? []) {
      chips.push({ key: `env-from:${envFrom}`, label: t('vaults.approval.sourceEnvFrom', { name: envFrom }), icon: KeyRound });
    }
    const { tags, skills } = partitionTags(source.tags);
    for (const skill of skills) chips.push({ key: `skill:${skill}`, label: t('vaults.approval.sourceSkill', { name: skill }), icon: Puzzle });
    for (const tag of tags) chips.push({ key: `tag:${tag}`, label: t('vaults.approval.sourceTag', { name: tag }), icon: Tag });
    return chips;
  }, [source, t]);
  const [thisSessionOnly, setThisSessionOnly] = useState(() => option?.session_binding_default !== false);
  // Approver-chosen agent access duration (protocol v2 §7.1): the daemon remembers the last choice,
  // so seed from `GET /api/vault/settings` and default to 5 min until it loads. Access requests only.
  const [grantDuration, setGrantDuration] = useState<GrantDurationChoice>(() =>
    isTotp || option?.default_grant_duration === 'one-time' ? 'one-time' : '300',
  );
  // Once the approver has picked a duration, the async settings seed must not clobber it if the GET
  // happens to resolve after the click.
  const grantTouchedRef = useRef(false);
  const pickGrantDuration = useCallback((next: GrantDurationChoice) => {
    grantTouchedRef.current = true;
    setGrantDuration(next);
  }, []);
  // A one-shot grant is always one-time regardless of the picker; everything downstream (submit,
  // persistence, the rendered control) reads this rather than the raw picker state.
  const effectiveGrantDuration: GrantDurationChoice = isOneShot ? 'one-time' : grantDuration;
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  // The last approval failed because avault needs its one-time Keychain authorization.
  const [needsAvaultAuthorization, setNeedsAvaultAuthorization] = useState(false);
  // The secure code did not finish downloading (a slow or lost connection): Retry is the Approve
  // button again, in place, with what the card shows now and Approve's own gate.
  const [canRetry, setCanRetry] = useState(false);
  const [signAddresses, setSignAddresses] = useState<SigningAddresses | null>(null);
  // The addresses this request signs as: a wallet's stored account snapshot, else the key's row.
  const signingAddresses = hdDerivation
    ? (hdAccount ? { eth: hdAccount.eth, ...hdBitcoinSigningAddress(hdAccount), solana: hdAccount.solana } : null)
    : signAddresses;
  const [copiedDigest, setCopiedDigest] = useState(false);
  const [deleteConfirmOpen, setDeleteConfirmOpen] = useState(false);

  const needsProtectedApproval = useMemo(() => vaultApprovalNeedsPasskey(request), [request]);

  useEffect(() => {
    const shouldSeedGrantDuration = !(isSign || isOneShot || isDelete || isTotp);
    // Fetch settings for timed grant defaults AND for any Protected approval (sign, one-shot,
    // TOTP, or timed) so fresh chats warm the two-passkey display names used on in-window failover.
    if (!shouldSeedGrantDuration && !needsProtectedApproval) return;
    if (typeof api.getVaultSettings !== 'function') return;
    let alive = true;
    api
      .getVaultSettings()
      .then((res) => {
        if (!alive || !res?.ok) return;
        if (res.passkey?.keys) setCachedProtectedPasskeyKeys(res.passkey.keys);
        if (shouldSeedGrantDuration && !grantTouchedRef.current) {
          setGrantDuration(grantChoiceFromLastTtl(res.settings?.last_grant_ttl));
        }
      })
      .catch(() => undefined);
    return () => {
      alive = false;
    };
  }, [api, isDelete, isOneShot, isSign, isTotp, needsProtectedApproval]);

  // Sign approvals: fetch the key's derived addresses (best-effort) so the human sees which
  // on-chain identity is about to sign — not just an opaque digest. Addresses are public.
  const signName = isSign ? card?.secret_name : undefined;
  useEffect(() => {
    if (!signName) {
      setSignAddresses(null);
      return;
    }
    let alive = true;
    api
      .listVaultSecrets()
      .then((res) => {
        if (alive) setSignAddresses(res.secrets?.find((s) => s.name === signName)?.signing_addresses ?? null);
      })
      .catch(() => undefined);
    return () => {
      alive = false;
    };
  }, [api, signName]);

  // Where passkeys can't run, the approver finishes this request in the browser instead; nothing
  // (no binding contexts, no sandbox ceremony) starts here. That includes a desktop app whose
  // in-app passkey step already failed on this page.
  const handoff = useVaultPasskeyHandoff();
  const prfFallback = useVaultPasskeyPrfFallback();
  const entryIssue = needsProtectedApproval ? vaultEntryIssue() : null;
  const approveInBrowser = entryIssue === 'desktop';
  const entryBlocked = !!entryIssue && !approveInBrowser;
  const canApprove = capabilities.can_use_vault_secrets;
  const canManageDelete = capabilities.can_manage_instance;
  // Set once this card has approved or denied its request, which is then no longer pending.
  const [resolved, setResolved] = useState(false);
  const sendBindings = useCallback(
    ({ requestId, duration }: BindingsKey) => api.createVaultAgentBindingsBatch({ request_id: requestId, grant_duration: duration }),
    [api],
  );
  const bindings = usePreparedRequest(
    canApprove && !isSign && !isDelete && !entryIssue && materials.length > 0 && option?.grant_id && !busy && !resolved
      ? { requestId: request.id, duration: grantDurationApiValue(effectiveGrantDuration) }
      : null,
    sendBindings,
    bindingsIssued,
    PREPARED_BINDINGS,
  );
  const sandboxReady = useVaultSandboxWarm(canApprove && needsProtectedApproval && !entryIssue);
  // An unsupported entry has actionable guidance, not an endless preparing spinner.
  const preparing = !entryIssue && !isDelete && !busy && (!sandboxReady || bindings.pending);

  useEffect(() => {
    if (canApprove && needsProtectedApproval && !entryIssue) void vault.refresh();
    // vault.refresh is stable (useCallback); only re-check when protected handling becomes required.
    // eslint-disable-next-line react-hooks-js/exhaustive-deps
  }, [canApprove, needsProtectedApproval, entryIssue]);

  const finish = useCallback(
    (run: () => Promise<void>) => {
      setBusy(true);
      setError(null);
      setNeedsAvaultAuthorization(false);
      setCanRetry(false);
      run()
        .catch((err: unknown) => {
          // This attempt moved the app to the browser hand-off, whose note now says what happened.
          if (isVaultPasskeyFallback(err)) return;
          const raw = errorMessage(err);
          // Cancel was pressed in the secure window itself: nothing to explain, the request still waits.
          if (raw === 'operation-cancelled') return;
          setError(raw === 'passkey-cancelled'
            ? t('vaults.protectedUnlock.errors.cancelled')
            : vaultErrorMessage(t, err, t('vaults.approval.errors.failed'), i18n?.language));
          setNeedsAvaultAuthorization(isAvaultAuthorizationRequired(err));
          const code = typeof err === 'object' && err !== null ? (err as { code?: unknown }).code : null;
          setCanRetry(code === 'sandbox_unreachable' || code === 'sandbox_offline');
        })
        .finally(() => setBusy(false));
    },
    [i18n?.language, t],
  );

  // Protected access with a session is bound to it: the daemon-signed contexts the sandbox consents
  // to carry that session's label, and the batch endpoint mints them from the request scope (no
  // session-scope choice), so granting any-session would exceed the session-labeled card the user
  // approved. But a session-less request (e.g. a CLI ask with no session) has nothing to bind to —
  // the daemon records session_id=None (unscoped) regardless — so don't force or claim binding
  // there. The "This session only" toggle is offered for standard access only.
  const hasRequestSession = Boolean(requestSession);
  const sessionBound = needsProtectedApproval && hasRequestSession ? true : thisSessionOnly;

  const failIfNotOk = (res: { ok: boolean; code?: string; message?: string }) => {
    if (!res.ok) {
      throw Object.assign(new Error(res.message || res.code || t('vaults.approval.errors.failed')), res.code ? { code: res.code } : {});
    }
  };

  const approveAccess = () =>
    finish(async () => {
      if (!option) throw new Error(t('vaults.approval.errors.noScope'));
      const grantId = option.grant_id?.trim();
      if (!grantId) throw new Error(t('vaults.approval.errors.failed'));
      // A protected secret with no hydrated unlock material means the request was read
      // without UI-audience hydration — fail clearly instead of taking the standard path
      // (which the daemon rejects for a protected secret anyway).
      if (isProtected && materials.length === 0) throw new Error(t('vaults.approval.errors.missingMaterial'));
      const durationValue = grantDurationApiValue(effectiveGrantDuration);
      if (materials.length === 0) {
        // No protected members (a hidden always-ask standard case) — metadata-only grant, no DEK.
        failIfNotOk(
          await api.createVaultGrant({
            request_id: request.id,
            grant_id: grantId,
            grant_duration: durationValue,
            this_session_only: sessionBound,
          }),
        );
      } else {
        // This click is the approval gesture, so it opens the sandbox authorization window before
        // any await; the sandbox then confirms in that window without a second launcher card.
        const authorizationWindow = openVaultAuthorizationWindow('approve_release');
        try {
          // Protected members — ONE batch of signed, value-free agent-delivery contexts covers the
          // whole selector, issued while the card was open; the sandbox then releases every DEK
          // behind ONE confirm (protocol v2 §7.1) as opaque HPKE blind boxes for the pinned
          // resident agent.
          const issued = await bindings.claim({ requestId: request.id, duration: durationValue });
          failIfNotOk(issued);
          const materialByName = new Map(materials.map((m) => [m.name, m]));
          const approveItems = issued.items.map((item) => {
            const material = materialByName.get(item.name);
            if (!material) throw new Error(t('vaults.approval.errors.missingMaterial'));
            return { material, context: item.context };
          });
          // One confirm card lists every member; the blind boxes come back in item order.
          const blindBoxes = await vault.approveProtectedRelease(approveItems, authorizationWindow?.id);
          if (blindBoxes.length !== issued.items.length) throw new Error(t('vaults.approval.errors.failed'));
          const deks: Array<{ name: string; dek_blindbox: BlindBox; approval: { nonce: string; expires_at_unix: number } }> =
            issued.items.map((item, index) => ({ name: item.name, dek_blindbox: blindBoxes[index], approval: item.approval }));
          failIfNotOk(
            await api.fulfillVaultAccessRequest(request.id, {
              grant_id: grantId,
              grant_duration: durationValue,
              this_session_only: sessionBound,
              agent_pubkey: issued.agent_pubkey,
              deks,
            }),
          );
        } finally {
          authorizationWindow?.close();
        }
      }
      // Remember the approver's choice as next time's default — but not for one-shot, where the
      // duration was forced to one-time (not chosen), so persisting it would wrongly bias the next
      // approval. Only an approval remembers it: issuing contexts for an open card does not.
      if (!isOneShot && !isTotp) void api.saveVaultSettings({ last_grant_ttl: durationValue }).catch(() => undefined);
      setResolved(true);
      onResolved({ kind: 'approved', requestType: 'access' });
    });

  const approveSign = () =>
    finish(async () => {
      const name = card?.secret_name;
      const scheme = delivery.scheme;
      if (!name || typeof signInput !== 'string' || !scheme) {
        throw new Error(t(signsMessage ? 'vaults.approval.errors.missingMessage' : 'vaults.approval.errors.missingDigest'));
      }
      // The approval repeats exactly what the card showed; the daemon rejects any other input.
      const signed = signsMessage ? { message_hex: signInput } : { digest: signInput };
      if (isProtected) {
        // Protected keypair: the sandbox opens + signs, parent submits only the public signature.
        const material = card?.secret_unlock_material;
        if (!material) throw new Error(t('vaults.approval.errors.missingMaterial'));
        const signingContext = delivery.signing_context ?? delivery.signingContext;
        if (!signingContext || typeof signingContext !== 'object') throw new Error(t('vaults.approval.errors.missingDigest'));
        // The daemon-signed sign context (protocol v2 §6.2) is attached to the request; the sandbox
        // renders + verifies it alongside the decoded signing payload.
        const operationContext =
          delivery.operation_context ?? (card as { operation_context?: VaultSignedOperationContext } | null)?.operation_context;
        if (!operationContext) throw new Error(t('vaults.approval.errors.missingMaterial'));
        // The sandbox signs with the account the signed release names; that must be the account this
        // request was persisted with, and a wallet request must carry one (contract rev0.7 §5).
        if (!sameProtectedDerivation(delivery.derivation, operationContext.release?.derivation)) {
          throw new Error(t('vaults.approval.errors.failed'));
        }
        // Open the sandbox authorization window from this click, before any await (see approveAccess).
        const authorizationWindow = openVaultAuthorizationWindow('sign');
        let sig: SignatureResult;
        try {
          sig = await vault.signProtectedRequest(material, signingContext, scheme as VaultSandboxSignScheme, operationContext, authorizationWindow?.id);
        } finally {
          authorizationWindow?.close();
        }
        const signature: Record<string, unknown> = { signature: sig.signature };
        if (sig.recovery_id != null) signature.recovery_id = sig.recovery_id;
        // A protected wallet account (contract rev0.7 §5): the completion repeats the persisted chain,
        // account and Bitcoin type and the signing context exactly; the daemon refuses anything else.
        const derivation = delivery.derivation;
        // A message, a wallet account and any other content are bound to the context they were requested with:
        // the daemon compares it with the stored request and refuses a completion that leaves it out.
        failIfNotOk(await api.signVaultDigest({
          name, request_id: request.id, ...signed, scheme, signature,
          ...(derivation ? { chain: derivation.chain, account: derivation.account } : {}),
          ...(derivation?.address_type ? { address_type: derivation.address_type } : {}),
          ...(signsMessage || derivation || protectedSignContent(signingContext) ? { signing_context: signingContext } : {}),
        }));
      } else {
        // Standard keypair: avault signs; we only relay the approved request.
        // A wallet's approval repeats the stored chain, account and any stored signing context exactly;
        // the daemon refuses an approval that would sign with another account or key.
        const persistedContext = delivery.signing_context ?? delivery.signingContext;
        failIfNotOk(await api.signVaultDigest({
          name, request_id: request.id, ...signed, scheme,
          ...(delivery.derivation ? { chain: delivery.derivation.chain, account: delivery.derivation.account } : {}),
          // The type is bound to the request: send it back exactly as asked, and nothing when it was not.
          ...(delivery.derivation?.address_type ? { address_type: delivery.derivation.address_type } : {}),
          ...(delivery.derivation && persistedContext ? { signing_context: persistedContext } : {}),
        }));
      }
      setResolved(true);
      onResolved({ kind: 'approved', requestType: 'sign' });
    });

  const approveDelete = useCallback(async () => {
    setBusy(true);
    setError(null);
    try {
      const result = await api.approveVaultDeleteRequest(request.id);
      if (!result.ok) throw new Error(result.message || result.code || t('vaults.approval.errors.failed'));
      setResolved(true);
      setDeleteConfirmOpen(false);
      onResolved({ kind: 'approved', requestType: 'delete' });
    } catch (err: unknown) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  }, [api, onResolved, request.id, t]);

  const deleteNeedsHold = isKeypair || isProtected;
  // The path this request signs with. A Bitcoin request names its type, whose path is the snapshot's
  // `bitcoin_path`; the account's `paths.bitcoin` is Taproot's, so it stands in only for Taproot.
  // Protected requests only: a standard request's context is never decoded, so it says nothing more.
  const signContext = delivery.signing_context ?? delivery.signingContext;
  const bitcoinInput = isSign && isProtected ? protectedBitcoinInput(signContext) : null;
  const signsContent = isSign && isProtected ? protectedSignContent(signContext) : null;
  const signingPath = hdDerivation ? hdSigningPath(hdAccount, hdDerivation.chain, hdAccount?.bitcoin_address_type ?? delivery.derivation?.address_type) : undefined;

  const deny = () =>
    finish(async () => {
      await api.denyVaultRequest(request.id);
      setResolved(true);
      onResolved({ kind: 'denied', requestType: isSign ? 'sign' : isDelete ? 'delete' : 'access' });
    });

  // The request is provided pre-loaded (hydrated by the inbox list), so there's no async
  // load to fail. A missing card means a malformed/non-approval request slipped through
  // the section filter — surface an error instead of rendering a broken form.
  if (!card) {
    return (
      <div className="flex flex-col gap-3">
        <div className="rounded-xl border border-destructive/40 bg-destructive/10 px-4 py-3 text-sm text-destructive-ink">
          {t('vaults.approval.errors.loadFailed')}
        </div>
        <div className="flex justify-end">
          <Button type="button" variant="ghost" onClick={onCancel}>
            {t('vaults.approval.close')}
          </Button>
        </div>
      </div>
    );
  }

  // An answer on its way from here finishes first and says itself how it went.
  if (ended && !busy && !resolved) return <VaultRequestEnded onClose={onCancel} />;

  // The named fields each secret of an access request hands over; a one-value secret has none to name.
  const fieldGroups = isSign || isDelete || isTotp || isKeypair ? [] : memberNames.flatMap((name) => {
    const metadata = option?.member_fields?.find((member) => member.name === name);
    const labels = metadata?.fields ?? materials
      .filter((material) => material.name === name || material.name.startsWith(`${name}.`))
      .map((material) => material.field ?? material.name.split('.')[1] ?? 'value');
    const shape = metadata ?? { kind: 'static', default_field: labels[0] ?? 'value', fields: labels };
    return labels.length > 0 && vaultHasNamedFieldShape(shape)
      ? [{ name, labels, defaultField: metadata?.default_field ?? undefined }]
      : [];
  });

  const fieldChips = ({ labels, defaultField }: { labels: string[]; defaultField?: string }) => labels.map((field) => (
    <Badge key={field} variant="outline" className={WRITTEN_CHIP}>
      {field}{field === defaultField ? ` · ${t('vaults.fields.default')}` : ''}
    </Badge>
  ));

  // A pending Solana signature may wait longer than its transaction stays valid (a minute or two,
  // unless it uses a durable nonce). The card does not parse the message, so the hint is shown for
  // every pending `ed25519` request (ui/design: vault/solana/approval) but a text or other content,
  // which does not expire; once this card or the daemon settles the request it is gone.
  const showBlockhashHint = isSign && signsMessage && !protectedSignContent(signContext) && request.status === 'pending' && !resolved;
  // A wallet whose address check failed in this browser is not signed with from here either.
  const walletBlocked = isSign && Boolean(hdDerivation) && Boolean(card?.secret_name) && isHdWalletBlocked(card?.secret_name ?? '');
  const approveDisabled = busy || preparing || entryBlocked || walletBlocked || !canApprove || (isDelete && !canManageDelete) || (!isSign && !isDelete && !option);

  return (
    <div className="flex min-w-0 flex-col gap-4">
      {/* Header — gold lock for access, violet pen for sign (ui/design: vault/approval/access, vault/approval/sign). */}
      <div className="flex items-start gap-3">
        <div
          className={cn(
            'flex size-10 shrink-0 items-center justify-center rounded-xl',
            isSign ? 'bg-violet/15 text-violet-ink' : isTotp ? 'bg-mint-soft text-mint-ink' : 'bg-gold/15 text-gold-ink',
          )}
        >
          {isDelete ? <Trash2 className="size-5" /> : isSign ? <PenTool className="size-5" /> : isTotp ? <Clock className="size-5" /> : <LockKeyhole className="size-5" />}
        </div>
        <div className="flex flex-col gap-0.5">
          <span className="text-[15px] font-semibold">
            {isDelete
              ? t('vaults.approval.deleteTitle')
              : isSign
                ? t('vaults.approval.signTitle')
                : isTotp
                  ? t('vaults.totp.approvalTitle')
                  : t('vaults.approval.accessTitle')}
          </span>
          <span className="text-xs text-muted-foreground">
            {isDelete
              ? t('vaults.approval.deleteSubtitle')
              : isSign
                ? t('vaults.approval.signSubtitle')
                : isTotp
                  ? t(effectiveGrantDuration === 'one-time' ? 'vaults.totp.approvalSubtitle' : 'vaults.totp.approvalSubtitleTimed')
                  : t('vaults.approval.accessSubtitle')}
          </span>
        </div>
      </div>

      <div className="h-px bg-border" />

      {/* Details — fixed human-review order: who asks (Session), what for (Reason / explicit silence),
          what will run or where it goes (Command / Egress), which secret and field. */}
      <div className="flex flex-col gap-3.5">
        {requestSession ? (
          <DetailRow label={t('vaults.approval.session')}>
            <VaultRequestSessionLink session={requestSession} textClassName="text-[13px]" />
          </DetailRow>
        ) : null}
        {requestReason ? (
          <DetailRow label={isDelete ? t('vaults.approval.deleteReason') : t('vaults.approval.reason')}>
            <span className="min-w-0 [overflow-wrap:anywhere] text-[13px] text-foreground">{requestReason}</span>
          </DetailRow>
        ) : showNoReasonNotice ? (
          <DetailRow label={t('vaults.approval.reason')}>
            <span role="note" className="flex min-w-0 items-start gap-1.5 text-[13px] text-gold-ink">
              <Info className="mt-0.5 size-3.5 shrink-0" />
              <span>{t('vaults.approval.noReason')}</span>
            </span>
          </DetailRow>
        ) : null}
        {!isSign && !isDelete && requestCommand ? (
          <DetailRow label={t('vaults.approval.command')}>
            {/* Full command in a wrapping scrollable code box — wrap at word boundaries first,
                then anywhere so a long unbroken token (URL, flag) can't push the dialog wide. */}
            <code className="block max-h-40 w-full overflow-y-auto whitespace-pre-wrap [overflow-wrap:anywhere] rounded-md border border-border/70 bg-surface-2 px-2 py-1.5 font-mono text-xs leading-relaxed">
              {requestCommand}
            </code>
          </DetailRow>
        ) : null}
        {!isSign && !isDelete && requestEgress ? (
          <DetailRow label={t('vaults.approval.egress')}>
            <span className="flex min-w-0 items-start gap-1.5 [overflow-wrap:anywhere] font-mono text-xs leading-relaxed text-foreground">
              <Globe className="mt-0.5 size-3.5 shrink-0 text-muted" />
              <code className="font-mono">{requestEgress}</code>
            </span>
          </DetailRow>
        ) : null}
        <DetailRow label={isSign ? t('vaults.approval.key') : t('vaults.approval.secret')}>
          {memberNames.length > 1 ? (
            memberNames.map((name) => {
              const origin = onePasswordMemberOrigin(option ? [option] : card?.grant_options, name);
              return origin ? (
                <span key={name} className="inline-flex min-w-0 max-w-full items-center gap-1.5">
                  <Badge variant="outline" className={WRITTEN_CHIP}>
                    {name}
                  </Badge>
                  <span className="min-w-0 truncate text-xs text-muted">
                    {t('vaults.onepassword.approvalOrigin', { title: origin.title, vault: origin.vaultTitle })}
                  </span>
                </span>
              ) : (
                <Badge key={name} variant="outline" className={WRITTEN_CHIP}>
                  {name}
                </Badge>
              );
            })
          ) : (
            <>
              <span className={WRITTEN_NAME}>{memberNames[0] ?? card?.secret_name ?? ''}</span>
              {(() => {
                const origin = onePasswordMemberOrigin(
                  option ? [option] : card?.grant_options,
                  memberNames[0] ?? card?.secret_name,
                );
                return origin ? (
                  <span className="min-w-0 max-w-full truncate text-xs text-muted">
                    {t('vaults.onepassword.approvalOrigin', { title: origin.title, vault: origin.vaultTitle })}
                  </span>
                ) : null;
              })()}
            </>
          )}
          {isTotp ? (
            <Badge variant="info" className="gap-1">
              <Clock className="size-3" />
              {t(effectiveGrantDuration === 'one-time' ? 'vaults.totp.approvalBadge' : 'vaults.totp.approvalBadgeTimed')}
            </Badge>
          ) : null}
          {isProtected ? (
            <Badge variant="warning">{t('vaults.protected')}</Badge>
          ) : (
            <Badge variant="secondary">{t('vaults.standard')}</Badge>
          )}
          {isKeypair ? (
            <Badge variant="outline" className="border-violet/40 bg-violet-soft text-violet-ink">
              <Wallet className="size-3" />
              {t('vaults.signing')}
            </Badge>
          ) : null}
        </DetailRow>
        {isDelete && namedDeleteFields.length ? (
          <span className="rounded-lg bg-destructive/5 px-3 py-2 text-xs text-muted">
            {t('vaults.approval.deleteFields', { fields: namedDeleteFields.join(', ') })}
          </span>
        ) : null}
        {isDelete && card.description ? (
          <DetailRow label={t('vaults.approval.description')}><span className="text-[13px] text-foreground">{card.description}</span></DetailRow>
        ) : null}
        {isDelete && card.tags?.length ? (
          <DetailRow label={t('vaults.approval.tags')}>{card.tags.map((tag) => <Badge key={tag} variant="outline" className={WRITTEN_TAG}>{tag}</Badge>)}</DetailRow>
        ) : null}
        {totpTargetLabel ? (
          <DetailRow label={t('vaults.totp.approvalFieldLabel')}>
            <span className={cn(WRITTEN_NAME, 'text-foreground')}>
              {totpTargetLabel}
            </span>
          </DetailRow>
        ) : null}
        {fieldGroups.length ? (
          <DetailRow label={t('vaults.fields.title')}>
            {/* One secret is already named in the row above; several each stand over their own fields. */}
            {memberNames.length === 1 ? fieldChips(fieldGroups[0]) : (
              <div className="flex w-full min-w-0 flex-col gap-3">
                {fieldGroups.map((group) => (
                  <div key={group.name} className="flex min-w-0 flex-col gap-1.5">
                    <span className={WRITTEN_NAME}>{group.name}</span>
                    <div className="flex flex-wrap items-center gap-1.5">{fieldChips(group)}</div>
                  </div>
                ))}
              </div>
            )}
          </DetailRow>
        ) : null}
        {walletBlocked ? <span role="alert" className="text-xs font-semibold text-destructive-ink">{t('vaults.hd.blocked')}</span> : null}
        {isSign && hdDerivation ? (
          <DetailRow label={t('vaults.approval.account')}>
            <span className="flex min-w-0 flex-col gap-1">
              <span className="flex min-w-0 items-center gap-2">
                <AccountIndex index={hdDerivation.account} />
                {hdAccount ? <span className="truncate text-[13px] font-semibold text-foreground">{accountName(hdAccount)}</span> : null}
                <Badge variant="outline">{hdDerivation.chain === 'evm' ? t('vaults.addresses.eth') : hdDerivation.chain === 'solana' ? t('vaults.addresses.solana')
                  // The type this request signs as; older requests without one are Taproot.
                  : t('vaults.addresses.btcWithType', { type: t(BTC_TYPE_LABEL[hdAccount?.bitcoin_address_type ?? delivery.derivation?.address_type ?? 'p2tr']) })}</Badge>
              </span>
              {signingPath ? (
                <span className="font-mono text-[11.5px] text-muted">{t('vaults.approval.path', { path: signingPath })}</span>
              ) : null}
            </span>
          </DetailRow>
        ) : null}
        {bitcoinInput ? (
          // ui/design: vault/signing/protected-btc-*
          <DetailRow label={t('vaults.approval.btcInput')}>
            <span className="flex min-w-0 flex-col gap-1">
              <Badge variant="outline" className="self-start">{bitcoinInput.code
                ? t('vaults.approval.btcInputType', { type: t(BTC_TYPE_LABEL[bitcoinInput.type]), code: bitcoinInput.code })
                : t(BTC_TYPE_LABEL[bitcoinInput.type])}</Badge>
              <span className="text-[12px] text-muted">{t('vaults.approval.btcInputNetwork', { network: bitcoinInput.network })}</span>
              <span className="text-[12px] leading-snug text-muted">{t('vaults.approval.btcInputReview')}</span>
            </span>
          </DetailRow>
        ) : null}
        {isSign ? (
          <VaultSigningIdentity
            scheme={delivery.scheme}
            addresses={signingAddresses}
            protectedKey={isProtected && isKeypair}
          />
        ) : null}
        {signsContent && signsContent !== 'digest' ? (
          <SignProtectedContent contentHex={signsContent.content} scheme={delivery.scheme} windowNext={!approveInBrowser} />
        ) : isSign && signsMessage && typeof signInput === 'string' ? (
          <SignMessage messageHex={signInput} scheme={delivery.scheme ?? 'ed25519'} address={signingAddresses?.solana} />
        ) : isSign && typeof signInput === 'string' ? (
          <DetailRow label={t('vaults.approval.digest')}>
            <div className="flex min-w-0 flex-1 flex-col gap-1.5">
              {/* Full digest in a copyable code box (break-all) — it's the exact bytes being
                  signed, so the user can verify it rather than trust an elision. */}
              <div className="flex min-w-0 items-start gap-2">
                <code className="min-w-0 break-all rounded-md bg-surface-2 px-2 py-1.5 font-mono text-[11.5px] leading-relaxed text-foreground">
                  {signInput}
                </code>
                <button
                  type="button"
                  onClick={() => {
                    // Shared helper: falls back to execCommand on LAN-HTTP where
                    // navigator.clipboard is unavailable (non-secure context).
                    void copyTextToClipboard(signInput).then((ok) => {
                      if (!ok) return;
                      setCopiedDigest(true);
                      window.setTimeout(() => setCopiedDigest(false), 1500);
                    });
                  }}
                  aria-label={t('vaults.approval.copyDigest')}
                  className="shrink-0 pt-1 text-muted transition-colors hover:text-foreground"
                >
                  {copiedDigest ? <Check className="size-3.5 text-mint-ink" /> : <Copy className="size-3.5" />}
                </button>
              </div>
              {delivery.scheme ? <Badge variant="secondary" className="self-start">{delivery.scheme}</Badge> : null}
              {/* A standard digest is a blind signature even when a context rides along: this path
                  never decodes it or checks it against the digest, so say so plainly. So is a
                  protected one that came without its content. */}
              {!isProtected || signsContent === 'digest' ? (
                <span role="note" className="text-[12px] leading-snug text-gold-ink">{t('vaults.approval.rawDigestNote')}</span>
              ) : null}
            </div>
          </DetailRow>
        ) : null}
        {showBlockhashHint ? (
          <span role="note" className="flex items-start gap-2 text-[12px] leading-snug text-muted">
            <Info className="mt-px size-3.5 shrink-0" />
            {t('vaults.approval.solanaBlockhashHint')}
          </span>
        ) : null}
      </div>

      <div className="h-px bg-border" />

      {/* Access grant summary (access only): how the set was selected and the fixed protected
          secret names to be granted. There is no scope picker — the grant is a fixed protected
          set determined by the request's selector. */}
      {!isSign && !isDelete ? (
        <div className="flex flex-col gap-3.5">
          {sourceChips.length > 0 ? (
            <DetailRow label={t('vaults.approval.source')}>
              {sourceChips.map((chip) => {
                const Icon = chip.icon;
                return (
                  <Badge key={chip.key} variant="outline" className={cn('gap-1', chip.mono ? WRITTEN_CHIP : WRITTEN_TAG)}>
                    <Icon className="size-3 shrink-0 text-muted" />
                    {chip.label}
                  </Badge>
                );
              })}
            </DetailRow>
          ) : null}
          {protectedNames.length > 0 ? (
            <DetailRow label={t('vaults.approval.protectedSecrets')}>
              {protectedNames.map((name) => (
                <Badge key={name} variant="warning" className={WRITTEN_CHIP}>
                  {name}
                </Badge>
              ))}
            </DetailRow>
          ) : null}
        </div>
      ) : null}

      {/* Protected approval: the sandbox performs any required passkey ceremony as part
          of the approval operation, so this card only shows the design's operation note. */}
      {entryBlocked ? <VaultEntryNotice issue={entryIssue} /> : isTotp && !approveInBrowser ? (
        <span className="flex items-start gap-2 rounded-lg bg-mint-soft px-3 py-2.5 text-[11.5px] text-foreground">
          <ShieldCheck className="mt-0.5 size-[15px] shrink-0 text-mint-ink" />
          {t(effectiveGrantDuration === 'one-time' ? 'vaults.totp.approvalNotice' : 'vaults.totp.approvalNoticeTimed')}
        </span>
      ) : needsProtectedApproval ? (
        <span className="flex items-start gap-2 rounded-lg bg-mint-soft px-3 py-2.5 text-[11.5px] text-foreground">
          <ShieldCheck className="mt-0.5 size-[15px] shrink-0 text-mint-ink" />
          {approveInBrowser ? (
            // Finished in the browser: say so, and for a signature also where its key stays, as the
            // browser's card does.
            <span className="flex flex-col gap-1">
              <span>{t(prfFallback ? 'vaults.protectedUnlock.browserPrfFallbackNote'
                : handoff === 'fallback' ? 'vaults.approval.browserFallbackNote' : 'vaults.approval.browserNote')}</span>
              {isSign ? <span>{t('vaults.approval.signNote')}</span> : null}
            </span>
          ) : isSign ? t('vaults.approval.signNote') : t('vaults.approval.accessNote')}
        </span>
      ) : null}

      {/* Agent access duration (access only) — the approver picks how long the agent may use the
          set (protocol v2 §7.1). "授权时长 / Agent access duration" language (§8): this is what the
          agent receives, distinct from the browser unlock window; never a countdown pill. It is chosen
          where the approval happens, so a browser handoff leaves it to the browser. */}
      {!isSign && !isDelete && !approveInBrowser ? (
        <div className="flex flex-col gap-1.5">
          <span className="text-[13px] font-medium text-foreground">{t('vaults.approval.grantDuration')}</span>
          <SegmentedRadio<GrantDurationChoice>
            value={effectiveGrantDuration}
            onChange={pickGrantDuration}
            disabled={busy || isOneShot}
            ariaLabel={t('vaults.approval.grantDuration')}
            options={[
              { id: 'one-time', label: t('vaults.approval.grantOneTime') },
              { id: '300', label: t('vaults.approval.grantMinutes', { count: 5 }) },
              { id: '1800', label: t('vaults.approval.grantMinutes', { count: 30 }) },
              { id: '3600', label: t('vaults.approval.grantOneHour') },
            ]}
          />
          <span className="text-[11px] text-muted-foreground">
            {isOneShot
              ? t('vaults.approval.grantOneShotHelp')
              : isTotp
                ? t('vaults.totp.approvalDurationHint')
                : effectiveGrantDuration === 'one-time'
                  ? t('vaults.approval.grantOneTimeHelp')
                  : t('vaults.approval.grantDurationHelp')}
          </span>
        </div>
      ) : null}

      {needsAvaultAuthorization ? (
        <AvaultAuthorizationNotice forceVisible />
      ) : error ? (
        <div className="flex flex-col gap-2 rounded-lg border border-destructive/40 bg-destructive/10 px-3 py-2 text-sm text-destructive-ink">
          {error}
          {canRetry ? (
            <Button
              type="button" variant="secondary" size="sm" className="self-start" disabled={approveDisabled}
              onClick={isSign ? approveSign : approveAccess}
            >
              <RefreshCw className="size-3.5" />
              {t('vaults.requests.retry')}
            </Button>
          ) : null}
        </div>
      ) : null}

      {/* Footer — wrap the action buttons onto a second row before squeezing the toggle label onto multiple lines on narrow phones. */}
      <div className="flex flex-wrap items-center gap-3">
        {!isSign && !isDelete && !needsProtectedApproval ? (
          <label className="flex shrink-0 items-center gap-2 whitespace-nowrap text-xs font-medium text-muted">
            <Switch
              checked={thisSessionOnly}
              onCheckedChange={setThisSessionOnly}
              label={t('vaults.approval.thisSessionOnly')}
              disabled={busy}
            />
            {t('vaults.approval.thisSessionOnly')}
          </label>
        ) : null}
        {!isSign && needsProtectedApproval && hasRequestSession ? (
          // Protected access with a session is session-bound (see `sessionBound`); show it read-only
          // so the scope the approver grants matches the session on the sandbox consent card. Hidden
          // for session-less requests, where the grant is unscoped and claiming binding would lie.
          <span className="flex shrink-0 items-center gap-1.5 whitespace-nowrap text-xs font-medium text-muted">
            <Link2 className="size-3.5 shrink-0" />
            {t('vaults.approval.sessionBound')}
          </span>
        ) : null}
        <div className="ml-auto flex items-center gap-2">
          <Button type="button" variant="outline" onClick={deny} disabled={busy || !canApprove}>
            {t('vaults.approval.deny')}
          </Button>
          {isDelete && !canManageDelete ? (
            <span className="text-xs text-muted">{t('vaults.approval.deleteManagementHint')}</span>
          ) : null}
          {isDelete ? (
            <Button
              type="button"
              variant="destructive"
              onClick={() => (deleteNeedsHold ? setDeleteConfirmOpen(true) : void approveDelete())}
              disabled={busy || !canApprove || !canManageDelete}
            >
              {busy ? <Loader2 className="size-4 animate-spin" /> : <Trash2 className="size-4" />}
              {t('vaults.delete')}
            </Button>
          ) : approveInBrowser ? (
            <Button
              type="button"
              onClick={() => {
                openVaultsInBrowser({ kind: 'request', requestId: request.id });
                onCancel();
              }}
              disabled={approveDisabled}
            >
              <ExternalLink className="size-4" />
              {t('vaults.approval.continueInBrowser')}
            </Button>
          ) : (
            <Button type="button" onClick={isSign ? approveSign : approveAccess} disabled={approveDisabled}>
              {busy || preparing ? (
                <Loader2 className="size-4 animate-spin" />
              ) : isSign ? (
                <PenTool className="size-4" />
              ) : isTotp ? (
                isProtected ? <ShieldCheck className="size-4" /> : <Clock className="size-4" />
              ) : (
                <Check className="size-4" />
              )}
              {isSign
                ? t('vaults.approval.sign')
                : isTotp
                  ? t(isProtected ? 'vaults.totp.approveProtectedButton' : 'vaults.totp.approveButton')
                  : t('vaults.approval.approve')}
            </Button>
          )}
        </div>
      </div>
      <ConfirmDialog
        open={deleteConfirmOpen}
        onOpenChange={setDeleteConfirmOpen}
        destructive
        title={t('vaults.deleteDialog.title', { name: card.secret_name ?? '' })}
        description={t('vaults.deleteDialog.description')}
        confirmLabel={t('vaults.delete')}
        holdSeconds={deleteNeedsHold ? 5 : 0}
        onConfirm={approveDelete}
      >
        {error ? (
          <div className="mb-3 rounded-lg border border-destructive/40 bg-destructive/10 px-3 py-2 text-sm text-destructive-ink">
            {error}
          </div>
        ) : null}
        {isKeypair ? (
          <div className="flex flex-col gap-2 rounded-[10px] border border-destructive/30 bg-destructive/5 px-3 py-2.5 text-[12.5px] leading-snug text-foreground">
            <span className="flex items-start gap-2"><AlertTriangle className="mt-0.5 size-4 shrink-0 text-destructive-ink" /><span>{t('vaults.deleteDialog.keypairIrreversible')}</span></span>
            <span className="flex items-start gap-2"><Wallet className="mt-0.5 size-4 shrink-0 text-destructive-ink" /><span>{t('vaults.deleteDialog.keypairFunds')}</span></span>
          </div>
        ) : null}
        {isProtected ? (
          <div className="flex flex-col gap-2 rounded-[10px] border border-gold/30 bg-gold/5 px-3 py-2.5 text-[12.5px] leading-snug text-foreground">
            <span className="flex items-start gap-2"><ShieldCheck className="mt-0.5 size-4 shrink-0 text-gold-ink" /><span>{t('vaults.deleteDialog.protectedUnlockNote')}</span></span>
          </div>
        ) : null}
      </ConfirmDialog>
    </div>
  );
};
