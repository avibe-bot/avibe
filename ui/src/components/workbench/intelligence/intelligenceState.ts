// Pure state derivations for the 智能 (Intelligence) page.
// Zero React or DOM dependencies; every time-dependent calculation accepts `now`
// so all scene variants and edge cases are deterministically unit-testable.
import {
  BALANCE_LOW_DAYS,
  balanceDays,
  balanceFailureKey,
  freshBalances,
  limitLeftPct,
  limitWasReset,
  shownBalances,
} from '@/components/settings/models/balanceProjection';
import {
  MODEL_HUB_ACCOUNT_PARAM,
  MODEL_HUB_SETTINGS_PATH,
  MODEL_HUB_TAB_PARAM,
  modelHubBalancePath,
} from '@/components/settings/models/modelHubRoutes';
import { modelSupplierCounts } from '@/components/settings/models/modelRows';
import {
  DAY_MS,
  quotaIsLive,
  quotaIsRetained,
  windowHasReset,
  windowLeftPct,
  windowResetAt,
} from '@/components/settings/models/quotaProjection';
import { classifySourceStatus } from '@/components/settings/models/sourceStateClassification';
import type {
  BalanceAccount,
  BalanceLimit,
  BalanceSource,
  BalanceSummary,
  QuotaSummary,
  QuotaWindow,
  ResolutionReason,
  Source,
  SourceQuota,
} from '@/components/settings/models/types';
import type {
  ModelBotSourceRef,
  ModelBotStatus,
  VibeAgentBrief,
} from '@/lib/apiClient/types';
import type { Bot, BotAvatar } from '@/lib/bots';

// ── Closed vocabulary ───────────────────────────────────────────────────

const KNOWN_RESOLUTION_REASONS: ReadonlySet<string> = new Set<ResolutionReason>([
  'quota_exhausted',
  'rate_limited',
  'server_error',
  'network',
  'recovery',
  'manual',
  'credential_expired',
  'request_refused',
  'model_unavailable',
  'credential_revoked',
  'credential_unreadable',
  'balance_exhausted',
  'account_banned',
  'plan_excludes_product',
  'spend_limit_reached',
  'permission_denied',
  'unclassified_error',
  'no_enabled_source',
  'no_eligible_source',
  'route_unconfigured',
  'set_aside',
  'source_missing',
  'model_unsupported',
]);

const VENDOR_DISPLAY_NAMES: Readonly<Record<string, string>> = {
  openai: 'OpenAI',
  codex: 'OpenAI',
  anthropic: 'Anthropic',
  claude: 'Anthropic',
  gemini: 'Gemini',
  google: 'Gemini',
  xai: 'Grok',
  deepseek: 'DeepSeek',
  kimi: 'Moonshot',
  moonshot: 'Moonshot',
  zhipuai: 'Zhipu AI',
  qwen: 'Qwen',
  mistral: 'Mistral',
  openrouter: 'OpenRouter',
  minimax: 'MiniMax',
};

const VENDOR_FAMILY_KEYS: Readonly<Record<string, string>> = {
  openai: 'openai',
  codex: 'openai',
  anthropic: 'anthropic',
  claude: 'anthropic',
  gemini: 'gemini',
  google: 'gemini',
  kimi: 'moonshot',
  moonshot: 'moonshot',
};

export function vendorDisplayName(vendor: string, fallback?: string | null): string {
  const key = vendor.trim().toLowerCase();
  return VENDOR_DISPLAY_NAMES[key] ?? (fallback?.trim() || vendor);
}

function vendorFamilyKey(vendor: string): string {
  const key = vendor.trim().toLowerCase();
  return VENDOR_FAMILY_KEYS[key] ?? key;
}

// ── Clock formatting ────────────────────────────────────────────────────

export type ResetClockKind = 'same_day' | 'tomorrow' | 'weekday' | 'date';

export interface ResetClock {
  atMs: number;
  kind: ResetClockKind;
}

function localDayStartMs(ms: number): number {
  const d = new Date(ms);
  return new Date(d.getFullYear(), d.getMonth(), d.getDate()).getTime();
}

/** Describes a future reset/recovery timestamp in the reader's local zone.
 *  Returns `null` once `atMs <= now` so an expired recovery hour never lingers. */
export function describeResetClock(iso: string | null | undefined, now: number): ResetClock | null {
  if (!iso) return null;
  const atMs = Date.parse(iso);
  if (Number.isNaN(atMs) || atMs <= now) return null;
  const diffDays = Math.round((localDayStartMs(atMs) - localDayStartMs(now)) / DAY_MS);
  if (diffDays === 0) return { atMs, kind: 'same_day' };
  if (diffDays === 1) return { atMs, kind: 'tomorrow' };
  if (diffDays > 1 && diffDays < 7) return { atMs, kind: 'weekday' };
  return { atMs, kind: 'date' };
}

/**
 * Formats a `ResetClock` in the reader's own local time zone:
 * - same day: `19:05`
 * - tomorrow: `明天 00:00` / `tomorrow 00:00`
 * - within 6 days: `周六 22:00` / `Sat 22:00`
 * - beyond 6 days: `1/15 22:00`
 */
export function formatResetClock(
  clock: ResetClock,
  locale: string,
  formatTomorrow: (time: string) => string,
): string {
  const time = new Intl.DateTimeFormat(locale, {
    hour: '2-digit',
    minute: '2-digit',
    hourCycle: 'h23',
  }).format(clock.atMs);
  if (clock.kind === 'same_day') return time;
  if (clock.kind === 'tomorrow') return formatTomorrow(time);
  if (clock.kind === 'weekday') {
    const weekday = new Intl.DateTimeFormat(locale, { weekday: 'short' }).format(clock.atMs);
    return `${weekday} ${time}`;
  }
  const monthDay = new Intl.DateTimeFormat(locale, { month: 'numeric', day: 'numeric' }).format(clock.atMs);
  return `${monthDay} ${time}`;
}

// ── Partner stop causes & rows ──────────────────────────────────────────

export type PartnerStoppedCause =
  | { kind: 'credential_expired'; sourceName: string | null }
  | { kind: 'balance_exhausted'; sourceName: string | null; isRelay: boolean }
  | { kind: 'no_model' }
  | { kind: 'no_source' }
  | { kind: 'hub_disabled' }
  | { kind: 'event_reason'; code: ResolutionReason };

export type PartnerStopped =
  | { kind: 'waiting'; until: ResetClock | null }
  | { kind: 'interrupted'; cause: PartnerStoppedCause | null };

export interface IntelligencePartnerRow {
  handle: string;
  agentName: string;
  sessionId: string;
  name: string;
  avatar: BotAvatar | null;
  main: boolean;
  /** Resolved model display name (or raw model id); `null` when none is set or unknown. */
  model: string | null;
  /** False when neither `/api/models/bots` nor a matching Agent row was read (draw nothing, never "还没有模型"). */
  modelKnown: boolean;
  /** Raw reasoning effort token (translated by the view via `effortLabel`). */
  effort: string | null;
  /** Current source name shown only when `usual === false` and `current_source` is set. */
  otherSource: string | null;
  /** Present ONLY when `GET /api/models/bots` reports `waiting`, `interrupted`, or `none`/`no_source` with non-empty sources. */
  stopped: PartnerStopped | null;
}

export function resolveStoppedCause(
  reason: string | null | undefined,
  actionSource: ModelBotSourceRef | null,
  isRelay = false,
): PartnerStoppedCause | null {
  if (!reason) return null;
  const code = reason.trim();
  if (!code) return null;
  const sourceName = actionSource?.display_name?.trim() || null;
  if (code === 'credential_expired') {
    return { kind: 'credential_expired', sourceName };
  }
  if (code === 'balance_exhausted') {
    return { kind: 'balance_exhausted', sourceName, isRelay };
  }
  if (code === 'hub_disabled' || code === 'gateway_off') {
    return { kind: 'hub_disabled' };
  }
  if (code === 'no_model' || code === 'no_source') {
    return { kind: code };
  }
  if (KNOWN_RESOLUTION_REASONS.has(code)) {
    return { kind: 'event_reason', code: code as ResolutionReason };
  }
  return null;
}

export function sameStoppedCause(
  a: PartnerStoppedCause | null,
  b: PartnerStoppedCause | null,
): boolean {
  if (a === null || b === null) return false;
  if (a.kind !== b.kind) return false;
  switch (a.kind) {
    case 'credential_expired':
      return b.kind === 'credential_expired' && a.sourceName === b.sourceName;
    case 'balance_exhausted':
      return b.kind === 'balance_exhausted' && a.sourceName === b.sourceName && a.isRelay === b.isRelay;
    case 'event_reason':
      return b.kind === 'event_reason' && a.code === b.code;
    case 'no_model':
    case 'no_source':
    case 'hub_disabled':
      return true;
  }
}

export function sameResetClock(a: ResetClock | null, b: ResetClock | null): boolean {
  if (a === null || b === null) return false;
  return a.kind === b.kind && Math.floor(a.atMs / 60_000) === Math.floor(b.atMs / 60_000);
}

export interface DerivePartnerRowsInput {
  bots: readonly Bot[];
  botStatuses: readonly ModelBotStatus[] | null;
  agents: readonly VibeAgentBrief[];
  sources: readonly Source[] | null;
  /** Used ONLY to recognize which `action_source.id` belongs to a `kind: "relay"` balance account. */
  balanceSummary?: BalanceSummary | null;
  sourcesReady?: boolean;
  displayName: (bot: Bot) => string;
  modelLabels?: Readonly<Record<string, string>>;
  now: number;
}

export function derivePartnerRows({
  bots,
  botStatuses,
  agents,
  sources,
  balanceSummary = null,
  sourcesReady = sources !== null,
  displayName,
  modelLabels,
  now,
}: DerivePartnerRowsInput): IntelligencePartnerRow[] {
  const statusByHandle = new Map((botStatuses ?? []).map((row) => [row.handle, row]));
  const agentByName = new Map(agents.map((agent) => [agent.name, agent]));

  // Only treat a source as a relay when `/api/models/balance` explicitly classifies
  // its account as `kind: "relay"` (never guess from `base_url`).
  const relaySourceIds = new Set<string>();
  for (const account of balanceSummary?.accounts ?? []) {
    if (account.kind !== 'relay') continue;
    for (const src of account.sources) relaySourceIds.add(src.source_id);
    for (const bal of account.balances) {
      for (const sid of bal.source_ids) relaySourceIds.add(sid);
    }
  }

  const discoveredLabels = new Map<string, string>();
  for (const source of sources ?? []) {
    for (const model of source.models) {
      if (model.display_name && !discoveredLabels.has(model.id)) {
        discoveredLabels.set(model.id, model.display_name);
      }
    }
  }
  const resolveModelLabel = (modelId: string | null | undefined): string | null => {
    const trimmed = modelId?.trim();
    if (!trimmed) return null;
    return modelLabels?.[trimmed] ?? discoveredLabels.get(trimmed) ?? trimmed;
  };

  const isConfirmedZeroSources = sourcesReady && (sources?.length ?? 0) === 0;

  return bots.map((bot) => {
    const status = statusByHandle.get(bot.handle);
    const agent = bot.agent_name ? agentByName.get(bot.agent_name) : undefined;

    if (status) {
      let stopped: PartnerStopped | null = null;
      if (status.state === 'waiting') {
        // `waiting` may also carry a `reason`; the page always shows only the time.
        stopped = { kind: 'waiting', until: describeResetClock(status.retry_at, now) };
      } else if (status.state === 'interrupted') {
        const isRelay = status.action_source ? relaySourceIds.has(status.action_source.id) : false;
        stopped = {
          kind: 'interrupted',
          cause: resolveStoppedCause(status.reason, status.action_source, isRelay),
        };
      } else if (status.state === 'none' && status.reason === 'no_source' && !isConfirmedZeroSources) {
        // `no_source` when the source list is non-empty (e.g. search-only keys) or unread:
        // the partner has a model set, so its row says 「现在没有模型可用」, not 「还没有模型」.
        stopped = { kind: 'interrupted', cause: null };
      }

      const model = status.state === 'none' ? null : resolveModelLabel(status.model);
      const effort = status.state === 'none' ? null : (status.reasoning_effort?.trim() || null);
      // Direct backend reports `current_source: null` -> never show "now via".
      const otherSource =
        status.state === 'ok' && status.usual === false && status.current_source?.display_name
          ? status.current_source.display_name
          : null;

      return {
        handle: bot.handle,
        agentName: bot.agent_name,
        sessionId: bot.session_id,
        name: displayName(bot),
        avatar: bot.avatar,
        main: bot.builtin,
        model,
        modelKnown: true,
        effort,
        otherSource,
        stopped,
      };
    }

    // Fallback when `/api/models/bots` is unread or 404: use matching VibeAgentBrief if
    // available; if neither `/api/models/bots` nor the Agent row is known (e.g. member
    // roster without `agent_name`), mark `modelKnown: false` so we never falsely say 「还没有模型」.
    if (agent) {
      return {
        handle: bot.handle,
        agentName: bot.agent_name,
        sessionId: bot.session_id,
        name: displayName(bot),
        avatar: bot.avatar,
        main: bot.builtin,
        model: resolveModelLabel(agent.model),
        modelKnown: true,
        effort: agent.reasoning_effort?.trim() || null,
        otherSource: null,
        stopped: null,
      };
    }

    return {
      handle: bot.handle,
      agentName: bot.agent_name,
      sessionId: bot.session_id,
      name: displayName(bot),
      avatar: bot.avatar,
      main: bot.builtin,
      model: null,
      modelKnown: false,
      effort: null,
      otherSource: null,
      stopped: null,
    };
  });
}

// ── Gateway summary ─────────────────────────────────────────────────────

export type IntelligenceGatewaySummary =
  | { kind: 'unread' }
  | { kind: 'empty' }
  | { kind: 'failing'; failing: number; models: number; sources: number }
  | { kind: 'ok'; models: number; sources: number };

export function deriveGatewaySummary(sources: readonly Source[] | null): IntelligenceGatewaySummary {
  if (sources === null) return { kind: 'unread' };
  if (sources.length === 0) return { kind: 'empty' };
  const failing = sources.filter(
    (source) => classifySourceStatus(source.state.status) === 'needs_user',
  ).length;
  const models = modelSupplierCounts(sources as Source[]).size;
  if (failing > 0) {
    return { kind: 'failing', failing, models, sources: sources.length };
  }
  return { kind: 'ok', models, sources: sources.length };
}

// ── Quota rows ──────────────────────────────────────────────────────────

export type QuotaAccountTag =
  /** The name the user gave the source. */
  | { kind: 'text'; text: string }
  /** Whose subscription it is, as the provider says: an email most of the time. */
  | { kind: 'account'; text: string }
  | { kind: 'fallback_index'; index: number };

export type IntelligenceQuotaRowState = 'ok' | 'reauth' | 'stale' | 'nodata' | 'error_unread';

export interface IntelligenceQuotaRow {
  id: string;
  vendor: string;
  name: string;
  plan: string | null;
  account: QuotaAccountTag | null;
  window: QuotaWindow | null;
  leftPct: number;
  resets: ResetClock | null;
  /** True when the chosen window's reset instant has already passed on an unrefreshed reading. */
  wasReset: boolean;
  state: IntelligenceQuotaRowState;
  fetchedAtMs: number | null;
  cards: number;
  to: string;
}

export function quotaTone(leftPct: number): 'empty' | 'low' | 'ok' {
  if (leftPct <= 0) return 'empty';
  if (leftPct <= 20) return 'low';
  return 'ok';
}

/** Picks the tightest window of a single subscription account: lowest remaining %,
 *  breaking 0% ties by latest reset (all spent windows must recover), and >0% ties
 *  by earliest reset. */
export function pickTightestQuotaWindow(
  windows: readonly QuotaWindow[],
  now: number,
): QuotaWindow | null {
  if (windows.length === 0) return null;
  let best = windows[0];
  let bestLeft = windowLeftPct(best, now);
  let bestReset = windowResetAt(best);

  for (let i = 1; i < windows.length; i += 1) {
    const candidate = windows[i];
    const left = windowLeftPct(candidate, now);
    const reset = windowResetAt(candidate);
    if (left < bestLeft) {
      best = candidate;
      bestLeft = left;
      bestReset = reset;
    } else if (left === bestLeft) {
      if (left <= 0) {
        if ((reset ?? Infinity) > (bestReset ?? Infinity)) {
          best = candidate;
          bestReset = reset;
        }
      } else if ((reset ?? Infinity) < (bestReset ?? Infinity)) {
        best = candidate;
        bestReset = reset;
      }
    }
  }
  return best;
}

function parseInstantMs(iso: string | null | undefined): number | null {
  if (!iso) return null;
  const ms = Date.parse(iso);
  return Number.isNaN(ms) ? null : ms;
}

function quotaRowSortRank(row: IntelligenceQuotaRow): [number, number] {
  // Designer's Look #6: a subscription needing re-login stands FIRST under 额度 (scene 3),
  // followed by used-up subscriptions, then ascending remaining percentage.
  if (row.state === 'reauth') return [0, row.leftPct];
  if (row.state === 'ok' && row.leftPct <= 0) return [1, 0];
  if (row.state === 'ok') return [2, row.leftPct];
  if (row.state === 'stale') return [3, row.leftPct];
  if (row.state === 'error_unread') return [4, 100];
  return [5, 100];
}

export function deriveQuotaRows(
  summary: QuotaSummary | null,
  now: number,
  /** Non-null when a later `/api/models/quota` read failed: retains last figures as stale with age. */
  readFailedAtMs: number | null = null,
): IntelligenceQuotaRow[] {
  if (!summary || summary.sources.length === 0) return [];

  const countsByVendor = new Map<string, number>();
  for (const source of summary.sources) {
    const family = vendorFamilyKey(source.vendor);
    countsByVendor.set(family, (countsByVendor.get(family) ?? 0) + 1);
  }
  const unnamedIndexByVendor = new Map<string, number>();

  const rows: IntelligenceQuotaRow[] = summary.sources.map((source: SourceQuota) => {
    const vendorName = vendorDisplayName(source.vendor, source.display_name);
    const family = vendorFamilyKey(source.vendor);
    let account: QuotaAccountTag | null = null;
    if ((countsByVendor.get(family) ?? 0) > 1) {
      const customName = source.display_name.trim();
      if (customName && customName.toLowerCase() !== vendorName.toLowerCase()) {
        account = { kind: 'text', text: customName };
      } else if (source.account_label?.trim()) {
        account = { kind: 'account', text: source.account_label.trim() };
      } else {
        const nextIdx = (unnamedIndexByVendor.get(family) ?? 0) + 1;
        unnamedIndexByVendor.set(family, nextIdx);
        account = { kind: 'fallback_index', index: nextIdx };
      }
    }

    const fetchedAtMs = parseInstantMs(source.fetched_at);
    const cards = source.reset_cards?.cards.reduce((sum, card) => sum + card.count, 0) ?? 0;
    const tightest = pickTightestQuotaWindow(source.windows, now);
    const leftPct = tightest ? windowLeftPct(tightest, now) : 100;
    const wasReset = tightest !== null && windowHasReset(tightest, now);
    const to = `${MODEL_HUB_SETTINGS_PATH}?${MODEL_HUB_TAB_PARAM}=quota&${MODEL_HUB_ACCOUNT_PARAM}=${encodeURIComponent(source.source_id)}`;

    if (source.state === 'auth_expired') {
      return {
        id: source.source_id,
        vendor: source.vendor,
        name: vendorName,
        plan: source.plan,
        account,
        window: tightest,
        leftPct,
        resets: null,
        wasReset: false,
        state: 'reauth',
        fetchedAtMs: fetchedAtMs ?? readFailedAtMs,
        cards,
        to,
      };
    }

    if (source.state === 'unsupported' || (source.state === 'ok' && source.windows.length === 0)) {
      return {
        id: source.source_id,
        vendor: source.vendor,
        name: vendorName,
        plan: source.plan,
        account,
        window: null,
        leftPct: 100,
        resets: null,
        wasReset: false,
        state: 'nodata',
        fetchedAtMs,
        cards,
        to,
      };
    }

    if (quotaIsLive(source) && tightest) {
      if (readFailedAtMs !== null) {
        return {
          id: source.source_id,
          vendor: source.vendor,
          name: vendorName,
          plan: source.plan,
          account,
          window: tightest,
          leftPct,
          resets: null,
          wasReset,
          state: 'stale',
          fetchedAtMs: fetchedAtMs ?? readFailedAtMs,
          cards,
          to,
        };
      }
      return {
        id: source.source_id,
        vendor: source.vendor,
        name: vendorName,
        plan: source.plan,
        account,
        window: tightest,
        leftPct,
        resets: describeResetClock(tightest.resets_at, now),
        wasReset,
        state: 'ok',
        fetchedAtMs,
        cards,
        to,
      };
    }

    if ((quotaIsRetained(source) || (source.state === 'error' && source.windows.length > 0 && fetchedAtMs !== null)) && tightest) {
      return {
        id: source.source_id,
        vendor: source.vendor,
        name: vendorName,
        plan: source.plan,
        account,
        window: tightest,
        leftPct,
        resets: null,
        wasReset,
        state: 'stale',
        fetchedAtMs: fetchedAtMs ?? readFailedAtMs,
        cards,
        to,
      };
    }

    return {
      id: source.source_id,
      vendor: source.vendor,
      name: vendorName,
      plan: source.plan,
      account,
      window: null,
      leftPct: 100,
      resets: null,
      wasReset: false,
      state: 'error_unread',
      fetchedAtMs,
      cards,
      to,
    };
  });

  return rows.sort((a, b) => {
    const [rankA, pctA] = quotaRowSortRank(a);
    const [rankB, pctB] = quotaRowSortRank(b);
    return rankA - rankB || pctA - pctB;
  });
}

// ── Balance rows ────────────────────────────────────────────────────────

export interface IntelligenceBalanceAmount {
  currency: string;
  amount: number;
  /** Zero or negative: nothing left; renders red and sorts first. */
  empty: boolean;
}

export interface IntelligenceBalanceLimit {
  period: BalanceLimit['period'];
  leftPct: number;
  resets: ResetClock | null;
  /** True when the chosen limit's reset instant has already passed on an unrefreshed reading. */
  wasReset: boolean;
}

export interface IntelligenceBalanceRow {
  id: string;
  kind: BalanceAccount['kind'];
  vendor: string | null;
  /** `null` for relay rows (view renders localized 「中转站」 / `Relay`); non-null for direct providers. */
  name: string | null;
  host: string | null;
  amounts: IntelligenceBalanceAmount[];
  /** Floored whole days remaining (`< 3` red, `< 1` says runs out today); `null` when unknown or stale. */
  lastsDays: number | null;
  /** Non-null when the balance reading is stale (using the balance's own `fetched_at`). */
  staleFetchedAtMs: number | null;
  /** Present for key_limit / plan accounts that report limits rather than a wallet balance. */
  limit: IntelligenceBalanceLimit | null;
  /** Copy key of why nothing was ever read here; the row then says that and no figure. */
  unreadKey: string | null;
  to: string;
}

/** Picks the tightest finite limit across a balance account's sources using the
 *  shared `limitLeftPct` authority (`used_pct: null` is unlimited and ignored;
 *  `limit: null` with numeric `used_pct` is a share-only plan and shows % left).
 *  Prefers fresh (`state === 'ok'`) keys whenever any exist so stale keys do not
 *  stand in as current limits. */
export function pickTightestBalanceLimit(
  sources: readonly BalanceSource[],
  now: number,
): IntelligenceBalanceLimit | null {
  const freshSources = sources.filter((source) => source.state === 'ok');
  const activeSources =
    freshSources.length > 0
      ? freshSources
      : sources.filter((source) => source.state !== 'error');

  let best: { limit: BalanceLimit; leftPct: number; resetAt: number | null } | null = null;
  for (const source of activeSources) {
    for (const limit of source.limits) {
      const leftPct = limitLeftPct(limit, now);
      if (leftPct === null) continue;
      const resetAt = parseInstantMs(limit.resets_at);
      if (!best || leftPct < best.leftPct) {
        best = { limit, leftPct, resetAt };
      } else if (leftPct === best.leftPct) {
        if (leftPct <= 0) {
          if ((resetAt ?? Infinity) > (best.resetAt ?? Infinity)) {
            best = { limit, leftPct, resetAt };
          }
        } else if ((resetAt ?? Infinity) < (best.resetAt ?? Infinity)) {
          best = { limit, leftPct, resetAt };
        }
      }
    }
  }
  if (!best) return null;
  return {
    period: best.limit.period,
    leftPct: best.leftPct,
    resets: describeResetClock(best.limit.resets_at, now),
    wasReset: limitWasReset(best.limit, now),
  };
}

function directAccountName(account: BalanceAccount): string {
  if (account.display_name?.trim()) return account.display_name.trim();
  const primary = account.sources[0];
  if (primary) return vendorDisplayName(primary.vendor, primary.display_name);
  return account.host || account.id;
}

function balanceRowUrgency(row: IntelligenceBalanceRow): [number, number] {
  if (row.unreadKey !== null) return [5, 0];
  if (row.limit) {
    return [row.limit.leftPct <= 0 ? 0 : 2, row.limit.leftPct];
  }
  if (row.amounts.some((a) => a.empty)) {
    return [0, Math.min(...row.amounts.filter((a) => a.empty).map((a) => a.amount))];
  }
  if (row.lastsDays !== null) {
    return [row.lastsDays < BALANCE_LOW_DAYS ? 1 : 3, row.lastsDays];
  }
  return [4, Infinity];
}

export function deriveBalanceRows(
  summary: BalanceSummary | null,
  now: number,
  /** Non-null when a later `/api/models/balance` read failed: keeps figures with their age. */
  readFailedAtMs: number | null = null,
): IntelligenceBalanceRow[] {
  if (!summary || summary.accounts.length === 0) return [];

  const rows: IntelligenceBalanceRow[] = [];
  for (const account of summary.accounts) {
    const primarySource = account.sources[0] ?? null;
    const vendor = account.kind === 'direct' ? (primarySource?.vendor ?? null) : null;
    const name = account.kind === 'direct' ? directAccountName(account) : null;
    const host = account.kind === 'relay' ? (account.host || null) : null;
    const to = modelHubBalancePath(account.id);

    if (account.state === 'error') {
      // Never read: said in its row, or the relay he uses most would be missing without a word.
      rows.push({
        id: account.id, kind: account.kind, vendor, name, host, amounts: [], lastsDays: null,
        staleFetchedAtMs: null, limit: null, unreadKey: balanceFailureKey(account), to,
      });
      continue;
    }

    const visibleBalances = shownBalances(account);
    if (visibleBalances.length > 0) {
      const fresh = freshBalances(account);
      // When any balance on the account is fresh, take amounts strictly from `fresh`
      // so an old stale wallet never stands unlabelled beside a current one.
      const displayedBalances = fresh.length > 0 ? fresh : visibleBalances;
      const amounts: IntelligenceBalanceAmount[] = displayedBalances.map((entry) => ({
        currency: entry.currency,
        amount: entry.amount,
        empty: entry.amount <= 0,
      }));
      const isStale = readFailedAtMs !== null || account.state === 'stale' || fresh.length === 0;
      const ownFetchedAtMs = (() => {
        const timestamps = displayedBalances
          .map((e) => parseInstantMs(e.fetched_at))
          .filter((ms): ms is number => ms !== null);
        if (timestamps.length > 0) return Math.min(...timestamps);
        return parseInstantMs(account.fetched_at) ?? readFailedAtMs;
      })();
      const staleFetchedAtMs = isStale ? ownFetchedAtMs : null;

      // Relay shows days only when exactly one fresh balance is shown; direct takes
      // the days of the first balance, matching Balance.tsx.
      let lastsDays: number | null = null;
      if (!isStale) {
        const daysSource =
          account.kind === 'relay'
            ? (fresh.length === 1 ? fresh[0] : null)
            : (fresh[0] ?? null);
        const days = daysSource ? balanceDays(daysSource) : null;
        if (days !== null && Number.isFinite(days)) {
          lastsDays = Math.max(0, days);
        }
      }

      rows.push({
        id: account.id,
        kind: account.kind,
        vendor,
        name,
        host,
        amounts,
        lastsDays,
        staleFetchedAtMs,
        limit: null,
        unreadKey: null,
        to,
      });
      continue;
    }

    const limit = pickTightestBalanceLimit(account.sources, now);
    if (limit) {
      const hasFreshLimitKey = account.sources.some((source) => source.state === 'ok');
      const isStale = readFailedAtMs !== null || account.state === 'stale' || !hasFreshLimitKey;
      const staleSourceFetchedAtMs = account.sources
        .filter((source) => source.state === 'stale')
        .map((source) => parseInstantMs(source.fetched_at))
        .filter((ms): ms is number => ms !== null);
      const staleFetchedAtMs = isStale
        ? (staleSourceFetchedAtMs.length > 0
            ? Math.min(...staleSourceFetchedAtMs)
            : (parseInstantMs(account.fetched_at) ?? readFailedAtMs))
        : null;
      rows.push({
        id: account.id,
        kind: account.kind,
        vendor,
        name,
        host,
        amounts: [],
        lastsDays: null,
        staleFetchedAtMs,
        limit,
        unreadKey: null,
        to,
      });
    }
  }

  return rows.sort((a, b) => {
    const [rankA, valA] = balanceRowUrgency(a);
    const [rankB, valB] = balanceRowUrgency(b);
    return rankA - rankB || valA - valB;
  });
}

// ── Low balance check for subtitle (3rd priority) ───────────────────────

export interface UrgentLowBalance {
  kind: BalanceAccount['kind'];
  /** Direct provider name; `null` for relay. */
  name: string | null;
  /** Floored whole days remaining (`0` means today, `1` or `2` means ~N days). */
  daysLeft: number;
}

/** Finds the lowest-days_left (< 3 days) FRESH balance entry that at least one partner
 *  is currently standing on (`partner.current_source.id` in `entry.source_ids`). */
export function findUrgentLowBalance(
  botStatuses: readonly ModelBotStatus[] | null,
  balanceSummary: BalanceSummary | null,
): UrgentLowBalance | null {
  if (!botStatuses || !balanceSummary) return null;
  const activeSourceIds = new Set<string>();
  for (const bot of botStatuses) {
    if (bot.current_source?.id) activeSourceIds.add(bot.current_source.id);
  }
  if (activeSourceIds.size === 0) return null;

  let best: { kind: BalanceAccount['kind']; name: string | null; rawDays: number } | null = null;
  for (const account of balanceSummary.accounts) {
    if (account.state !== 'ok') continue;
    for (const entry of freshBalances(account)) {
      if (entry.days_left === null || !Number.isFinite(entry.days_left)) continue;
      if (entry.days_left >= BALANCE_LOW_DAYS) continue;
      if (!entry.source_ids.some((id) => activeSourceIds.has(id))) continue;
      if (!best || entry.days_left < best.rawDays) {
        best = {
          kind: account.kind,
          name: account.kind === 'direct' ? directAccountName(account) : null,
          rawDays: entry.days_left,
        };
      }
    }
  }
  if (!best) return null;
  return {
    kind: best.kind,
    name: best.name,
    daysLeft: Math.max(0, Math.floor(best.rawDays)),
  };
}

// ── Subtitle (the one sentence under the title) ─────────────────────────

export type IntelligenceSubtitleTail =
  | { kind: 'none' }
  | { kind: 'quota_one'; name: string; account: QuotaAccountTag | null; resets: ResetClock | null }
  | { kind: 'quota_many'; count: number; earliestResets: ResetClock | null }
  | { kind: 'low_balance'; balance: UrgentLowBalance };

export type IntelligenceSubtitle =
  | { kind: 'viewer_unread' }
  | { kind: 'viewer_empty' }
  | { kind: 'viewer_count'; count: number }
  | { kind: 'no_sources'; singlePartnerName: string | null }
  | { kind: 'unknown' }
  | { kind: 'stopped'; names: string[]; until: ResetClock | null; cause: PartnerStoppedCause | null }
  | { kind: 'no_model'; names: string[] }
  | { kind: 'ok'; singlePartnerName: string | null; partnerCount: number; tail: IntelligenceSubtitleTail };

export interface DeriveSubtitleInput {
  canReadModels: boolean;
  /** False when `/api/bots` failed on first load: never claim 「还没有可以对话的伙伴。」. */
  botsListed?: boolean;
  partners: readonly IntelligencePartnerRow[];
  botStatuses: readonly ModelBotStatus[] | null;
  botStatusesReady: boolean;
  sourcesReady: boolean;
  sourcesCount: number;
  quotaRows: readonly IntelligenceQuotaRow[];
  balanceSummary: BalanceSummary | null;
  balanceReadFailed?: boolean;
}

export function deriveIntelligenceSubtitle({
  canReadModels,
  botsListed = true,
  partners,
  botStatuses,
  botStatusesReady,
  sourcesReady,
  sourcesCount,
  quotaRows,
  balanceSummary,
  balanceReadFailed = false,
}: DeriveSubtitleInput): IntelligenceSubtitle {
  if (!botsListed) {
    return canReadModels ? { kind: 'unknown' } : { kind: 'viewer_unread' };
  }

  if (!canReadModels) {
    return partners.length === 0
      ? { kind: 'viewer_empty' }
      : { kind: 'viewer_count', count: partners.length };
  }

  const statusByHandle = new Map((botStatuses ?? []).map((row) => [row.handle, row]));
  const hasHealthyPartner =
    botStatusesReady &&
    partners.some((partner) => statusByHandle.get(partner.handle)?.state === 'ok');

  // First-use empty state ONLY when sources were actually read, there are none,
  // and `/api/models/bots` does not already report a healthy partner.
  if (sourcesReady && sourcesCount === 0 && !hasHealthyPartner) {
    return {
      kind: 'no_sources',
      singlePartnerName: partners.length === 1 ? partners[0].name : null,
    };
  }

  if (partners.length === 0) {
    return botStatusesReady ? { kind: 'viewer_empty' } : { kind: 'unknown' };
  }

  // "All partners have a model" may ONLY be said when the server answered for every one.
  const everyPartnerAnswered =
    botStatusesReady && partners.every((partner) => statusByHandle.has(partner.handle));
  if (!everyPartnerAnswered) {
    return { kind: 'unknown' };
  }

  // 1st priority: stopped partner(s).
  const stoppedPartners = partners.filter(
    (partner): partner is IntelligencePartnerRow & { stopped: PartnerStopped } =>
      partner.stopped !== null,
  );
  if (stoppedPartners.length > 0) {
    const names = stoppedPartners.map((partner) => partner.name);
    const first = stoppedPartners[0].stopped;
    if (first.kind === 'waiting' && first.until !== null) {
      const allSameTime = stoppedPartners.every(
        (partner) => partner.stopped.kind === 'waiting' && sameResetClock(partner.stopped.until, first.until),
      );
      return { kind: 'stopped', names, until: allSameTime ? first.until : null, cause: null };
    }
    if (first.kind === 'interrupted' && first.cause !== null) {
      const allSameCause = stoppedPartners.every(
        (partner) =>
          partner.stopped.kind === 'interrupted' && sameStoppedCause(partner.stopped.cause, first.cause),
      );
      return { kind: 'stopped', names, until: null, cause: allSameCause ? first.cause : null };
    }
    return { kind: 'stopped', names, until: null, cause: null };
  }

  // 2nd priority (in the place of stopped, after it in rank): partner(s) without a model selected.
  const noModelPartners = partners.filter(
    (partner) => statusByHandle.get(partner.handle)?.state === 'none',
  );
  if (noModelPartners.length > 0) {
    return { kind: 'no_model', names: noModelPartners.map((partner) => partner.name) };
  }

  const singlePartnerName = partners.length === 1 ? partners[0].name : null;

  // 3rd priority: live used-up subscription(s).
  const emptyQuotas = quotaRows.filter((row) => row.state === 'ok' && row.leftPct <= 0);
  if (emptyQuotas.length === 1) {
    return {
      kind: 'ok',
      singlePartnerName,
      partnerCount: partners.length,
      tail: {
        kind: 'quota_one',
        name: emptyQuotas[0].name,
        account: emptyQuotas[0].account,
        resets: emptyQuotas[0].resets,
      },
    };
  }
  if (emptyQuotas.length > 1) {
    let earliest: ResetClock | null = null;
    for (const row of emptyQuotas) {
      if (row.resets && (!earliest || row.resets.atMs < earliest.atMs)) {
        earliest = row.resets;
      }
    }
    return {
      kind: 'ok',
      singlePartnerName,
      partnerCount: partners.length,
      tail: { kind: 'quota_many', count: emptyQuotas.length, earliestResets: earliest },
    };
  }

  // 4th priority: fresh low balance (< 3 days) that a partner is currently standing on.
  const lowBalance = balanceReadFailed ? null : findUrgentLowBalance(botStatuses, balanceSummary);
  if (lowBalance) {
    return {
      kind: 'ok',
      singlePartnerName,
      partnerCount: partners.length,
      tail: { kind: 'low_balance', balance: lowBalance },
    };
  }

  return {
    kind: 'ok',
    singlePartnerName,
    partnerCount: partners.length,
    tail: { kind: 'none' },
  };
}
