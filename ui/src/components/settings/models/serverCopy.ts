import type { TranslationKey } from '@/i18n/types';
// Rendering an i18n key the SERVER chose, safely.
//
// Two kinds of key reach this page from the backend. Closed vocabularies —
// `SourceState.detail_key`, `ProbeResult.error` — are declared member-by-member
// in the contract schemas, so contractLocaleKeys.test.ts can enumerate them and
// fail the build when a bundle is missing one. Open ones cannot be: the
// oauth-flow's `instructions_key` / `error_key` and a migration item's
// `notes_key` are described as free-form runtime-declared keys, so no test can
// know their membership ahead of time and any of them can be absent from a bundle
// at runtime — a new adapter rev is enough.
//
// i18next's default for a missing key is the key itself, so the honest failure
// mode without this helper is a machine string ("models.migration.some_future_code")
// rendered to a user as if it were a sentence. This turns that into
// the generic copy the surrounding UI already has for the same situation.
//
// Not in format.ts on purpose: that module is deliberately i18n-free (its callers
// wrap what it returns), and this one has to take `t`.
import type { TFunction } from 'i18next';

/**
 * Translate a server-declared key, falling back to `fallbackKey` when the bundle
 * has no entry for it. Returns null when neither resolves — omit `fallbackKey`
 * for optional copy, where rendering nothing is the honest degradation.
 */
export const serverText = (
  t: TFunction,
  key: string | null | undefined,
  fallbackKey?: TranslationKey,
): string | null => {
  // Resolve the value for inspection; returnObjects here is not a list consumer.
  const textResolutionOptions = { defaultValue: '', returnObjects: true } as const;
  if (key) {
    // `defaultValue: ''` rather than the fallback text itself: i18next returns
    // the default for a missing key, and an empty one lets us tell "missing" from
    // "translated to something" without string-comparing against the key.
    const translated = t(key, textResolutionOptions);
    if (typeof translated === 'string' && translated) return translated;
  }
  if (!fallbackKey) return null;
  const generic = t(fallbackKey, textResolutionOptions);
  return typeof generic === 'string' && generic ? generic : null;
};

/** A local credential that could not be sealed keeps its own sentence, never
 * "Model Hub is unavailable". One-time approval and desktop-session refusals
 * keep the sentences and authorisation action they already have. */
export const avaultAuthorizationFailure = (detail: string | null | undefined): boolean =>
  detail === 'modelHub.errors.avault_authorization_required';

const CREDENTIAL_STORAGE_COPY: Readonly<Record<string, TranslationKey>> = {
  'modelHub.errors.credential_storage_keychain': 'modelHub.errors.credential_storage_keychain',
  'modelHub.errors.credential_storage_unavailable': 'modelHub.errors.credential_storage_unavailable',
  'modelHub.errors.credential_storage_unreadable': 'modelHub.errors.credential_storage_unreadable',
  'modelHub.errors.avault_authorization_required': 'errors.avault_authorization_required',
  'modelHub.errors.outside_gui_session': 'errors.outside_gui_session',
  'modelHub.errors.stale_login_session': 'errors.stale_login_session',
};

export const credentialStorageFailureKey = (detail: string | null | undefined): TranslationKey | null =>
  CREDENTIAL_STORAGE_COPY[detail ?? ''] ?? null;

const CREDENTIAL_STORAGE_CODES = new Set([
  'credential_storage_unavailable',
  'avault_authorization_required',
  'outside_gui_session',
  'stale_login_session',
]);

const CREDENTIAL_STORAGE_DETAILS = new Set(Object.keys(CREDENTIAL_STORAGE_COPY));

/** This server answer proves the write was refused before anything persisted:
 * retrying is safe and the draft is editable again. */
export const settledCredentialStorageFailure = (
  failure: { code?: string; detail?: string; serverNamed?: boolean } | null,
): boolean => {
  if (!failure?.serverNamed) return false;
  const code = failure.code?.startsWith('modelHub.errors.')
    ? failure.code.slice('modelHub.errors.'.length)
    : failure.code;
  return CREDENTIAL_STORAGE_CODES.has(code ?? '')
    || CREDENTIAL_STORAGE_DETAILS.has(failure.detail ?? '');
};

/**
 * Which journey a terminal OAuth failure belongs to. Required, not optional: the
 * SAME server code means two different things to the user depending on it, and a
 * default would silently pick one.
 */
export type OAuthJourney = 'connect' | 'reauth';

/**
 * The failure codes raised while MATERIALIZING the terminal flow, not while
 * authorizing it (api.md → POST /sources errors). The vendor said yes; what came
 * after it didn't.
 *
 * Membership is 「this code can ONLY arise after terminal success」, and that is
 * what disqualified `engine_down`. It is the engine-outage catch-all: every
 * `_oauth_call` maps `EngineUnavailableError` — and any unexpected exception —
 * onto it, and `_oauth_status` is one of its callers, so a plain outage during
 * polling produces it while the flow is still pending. Reading it as
 * materialization made a reauth announce 「已重新登录，但这个来源还是不可用」 for a
 * sign-in that had not happened, which is the one claim the user cannot check.
 *
 * It falls through to `generic` (「连接失败，请重试」) rather than to a line naming
 * the engine, because the same code is also raised for
 * `NativeOAuthUnavailableError`: 「中枢没有响应」 would be false on the native
 * channel, the same false-on-the-channel-reading-it problem the copy in this
 * lane keeps hitting. Generic states the outage and asks for a retry, which is
 * true whichever phase it interrupted.
 */
const MATERIALIZE_CODES = ['discovery_failed', 'migration_item_conflict'];

/**
 * A terminal-response failure code → the copy for it, for THIS journey.
 *
 * Keeping 「授权没成」 apart from 「授权成了，后面没成」 is why the second branch
 * exists at all. The journey argument is why it is right: a create that gets there
 * has no Source yet, so 「couldn't create the source」 is the whole truth — but a
 * reauth is repairing a source that already exists, and `_materialize_reauth`
 * clears it and marks it unavailable before answering `discovery_failed`. Telling
 * that user their source could not be CREATED names the wrong object and hides the
 * thing that just happened to the one they have.
 */
export const oauthCredentialStorageFailureKey = (
  detail: string | null | undefined,
): TranslationKey | null =>
  detail === 'modelHub.errors.credential_storage_unreadable'
    ? 'modelHub.errors.credential_storage_unreadable'
    : null;

export const oauthFailureKey = (
  code: string | undefined,
  journey: OAuthJourney,
  detail?: string | null,
): TranslationKey =>
  oauthCredentialStorageFailureKey(detail)
    ?? (code && MATERIALIZE_CODES.includes(code)
      ? journey === 'reauth'
        ? 'settings.models.oauth.error.finalizeReauth'
        : 'settings.models.oauth.error.finalize'
      : 'settings.models.oauth.error.generic');

/**
 * The provider refused a pasted value without touching the flow (api.md
 * `submission_rejected`). Not a failure of the flow: it is still waiting, so the
 * dialog keeps the input and says what to paste instead.
 */
export const SUBMISSION_REJECTED_FAILURE = 'submission_rejected';
export const PASTE_REJECTED_KEY: TranslationKey = 'settings.models.oauth.callback.rejected';
const PASTE_OTHER_ATTEMPT_KEY: TranslationKey = 'settings.models.oauth.callback.otherAttempt';
const SUBMISSION_OTHER_ATTEMPT_DETAIL = 'modelHub.errors.submission_rejected_other_attempt';

/** What to paste instead, by why the server refused the value. */
export const pasteRejectedKey = (detail: string | undefined): TranslationKey =>
  detail === SUBMISSION_OTHER_ATTEMPT_DETAIL ? PASTE_OTHER_ATTEMPT_KEY : PASTE_REJECTED_KEY;

// A browser that cannot load the loopback callback page often copies its address
// without the scheme (`localhost:1455/auth/callback?code=…`). Same rule as the
// server's `_oauth_callback_address`: a loopback or IP host is an address on its
// own, with or without a port; a named host needs a port, path or query, since
// `a.b.c` alone may be a code. A provider code carries none of them.
const SCHEMELESS_CALLBACK_ADDRESS =
  /^(?:(?:localhost|\[[0-9a-f:.]+\]|\d{1,3}(?:\.\d{1,3}){3})(?::\d{1,5})?(?:[/?]|$)|(?:[a-z0-9-]+\.)+[a-z]{2,}(?::\d{1,5}(?:[/?]|$)|[/?]))/i;

/**
 * Whether a pasted callback address carries the provider's answer. The engine
 * reads `code` (or `error`) off the address and refuses anything without one, so
 * a page address copied from the provider's own site — the usual mistake — is
 * caught here before it costs a round trip. A bare value is sent as a code.
 */
export const callbackValueCarriesResult = (value: string): boolean => {
  const trimmed = value.trim();
  const address = /^https?:\/\//i.test(trimmed)
    ? trimmed
    : trimmed.includes('?') || SCHEMELESS_CALLBACK_ADDRESS.test(trimmed)
      ? `http://${trimmed.replace(/^\/+/, '')}`
      : null;
  if (address === null) return trimmed.length > 0;
  try {
    const params = new URL(address).searchParams;
    return Boolean(params.get('code')?.trim() || params.get('error')?.trim() || params.get('error_description')?.trim());
  } catch {
    return false;
  }
};

/** Start-route failures have not reached provider authorization yet. */
export const NATIVE_SUBSCRIPTION_EXISTS_FAILURE = 'modelHub.errors.native_subscription_exists';
export const NATIVE_LOGIN_IN_PROGRESS_FAILURE = 'modelHub.errors.native_login_in_progress';

export const oauthStartFailureKey = (code: string | undefined): TranslationKey =>
  code === 'modelHub.errors.credential_storage_unreadable'
    ? 'modelHub.errors.credential_storage_unreadable'
    : code === NATIVE_SUBSCRIPTION_EXISTS_FAILURE
    ? 'settings.models.addSub.error.alreadyBound'
    : code === NATIVE_LOGIN_IN_PROGRESS_FAILURE
      ? 'settings.models.addSub.error.loginInProgress'
    : code === 'engine_down' || code === 'modelHub.errors.engine_down'
      ? 'settings.models.addSub.error.engineDown'
      : 'settings.models.addSub.error.startFailed';

/**
 * Why a backend model catalog refused to save.
 *
 * Each code names a different next step — fix an id, drop a duplicate, clear a
 * route, re-read a list the server owns — so collapsing them into one sentence
 * would leave the user retrying an edit that cannot succeed. The table is the
 * closed set this UI has copy for; anything else falls to the generic sentence,
 * because a `modelHub.errors.*` key lives in the backend bundle and would
 * otherwise render to the user as a machine string.
 */
const CATALOG_SAVE_FAILURE_COPY: Readonly<Record<string, TranslationKey>> = {
  // authority-consumer: catalog.guard.error backend_model_in_route
  // authority-consumer: candidate.error candidate_suppliers_changed
  'modelHub.errors.backend_model_in_route': 'settings.models.gateway.catalog.saveRouted',
  'modelHub.errors.candidate_suppliers_changed': 'settings.models.gateway.catalog.saveSuppliersChanged',
  'modelHub.errors.backend_model_conflict': 'settings.models.gateway.catalog.saveConflict',
  'modelHub.errors.backend_model_id_invalid': 'settings.models.gateway.catalog.saveIdInvalid',
  'modelHub.errors.backend_model_duplicate': 'settings.models.gateway.catalog.saveDuplicate',
  'modelHub.errors.backend_model_locked': 'settings.models.gateway.catalog.saveLocked',
  'modelHub.errors.backend_model_origin_immutable':
    'settings.models.gateway.catalog.saveOriginImmutable',
  'modelHub.errors.backend_model_catalog_invalid': 'settings.models.gateway.catalog.saveInvalid',
};

/** `code` names the one refusal that comes without a sentence of its own: the
 *  stores were busy and nothing was written, so the same save can simply be
 *  pressed again. */
export const catalogSaveFailureKey = (detail: string | undefined, code?: string): TranslationKey =>
  CATALOG_SAVE_FAILURE_COPY[detail ?? '']
    ?? (code === 'backend_model_store_busy' ? 'settings.models.gateway.catalog.saveBusy' : 'settings.models.gateway.catalog.saveFailed');

/**
 * Whether a refused save is the one the server can answer AFTER it has already
 * written.
 *
 * `set_agent_models` commits the catalog and only then asks the backend to load
 * it, so `engine_down` is the single code that arrives with the user's rows on
 * disk and out of use. Every other code refused the write itself — a re-read
 * that happens to match the draft only means someone else arrived at the same
 * list, and reporting THAT as 「stored but not loaded」 would describe a write
 * this server never made.
 */
export const catalogSaveLeftUnloaded = (code: string | undefined, detail: string | undefined): boolean =>
  code === 'engine_down' || detail === 'modelHub.errors.engine_down';

/**
 * The refusal a tier edit gets when the server owns that model's declaration.
 *
 * The UI does not normally offer the write — an `upstream`/`catalog` row renders
 * its provenance badge and no editor at all — so reaching this code means the
 * two disagreed: a refresh applied a rung while the editor was open, another
 * surface changed the source, or the call came from outside this page. That is
 * a state race, not a transport failure, which is why it needs copy of its own:
 * the generic "The tier was not saved" offers a retry that cannot succeed, and
 * retrying a decision the server has already made is the one thing this user
 * must not do.
 *
 * Matched on the code AND on the backend i18n key, because the two response
 * shapes in this API put the same fact in different fields (`error` for
 * `source_not_found`, `detail` for every `modelHub.errors.*` catalog refusal)
 * and this client should not depend on which one the new guard picks.
 */
export const TIER_EDIT_MANAGED_FAILURE = 'source_model_tiers_managed';

export const tierEditRefusedAsManaged = (
  failure: { code: string; detail?: string } | null | undefined,
): boolean =>
  failure?.code === TIER_EDIT_MANAGED_FAILURE
  || failure?.code === `modelHub.errors.${TIER_EDIT_MANAGED_FAILURE}`
  || failure?.detail === TIER_EDIT_MANAGED_FAILURE
  || failure?.detail === `modelHub.errors.${TIER_EDIT_MANAGED_FAILURE}`;

/**
 * Why a models.dev fill produced nothing.
 *
 * The server names the one cause that is not about this machine: the upstream
 * catalog is down. That distinction is worth copy of its own, because the user's
 * way forward is to stop retrying and type the fields in — every one of them is
 * editable whether or not a fill ever succeeds.
 */
export const modelsDevFillFailureKey = (detail: string | undefined): TranslationKey =>
  detail === 'modelHub.errors.models_dev_unavailable'
    ? 'settings.models.gateway.modelEditor.fillUnavailable'
    : 'settings.models.gateway.modelEditor.fillFailed';
