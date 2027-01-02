// Pure parsing of an API error body. Lives outside ApiContext so the response
// contract stays unit-testable without mounting a provider (see ApiErrorParse.test.ts);
// ``handleApiError`` is the only place that turns these answers into side effects.

/** Machine error codes whose ``_coded_error_response``
 *  (``{ ok: false, code, message, error: { code, message } }``) already carries
 *  a server-localized, user-ready rejection sentence selected from ``Accept-Language``.
 *  Callers render ``message`` verbatim instead of feeding dynamic assistant names
 *  through ``t('errors....')``. */
export const CONFIGURED_ASSISTANT_SEND_ERROR_CODES: ReadonlySet<string> = new Set([
  'assistant_disabled',
  'assistant_removed',
  'agent_assistant_unavailable',
]);

/** Machine error codes returned by ``POST /api/sessions`` when starting a chat
 *  outside a Project fails with a server-localized user-ready explanation. */
export const ROOT_CHAT_START_ERROR_CODES: ReadonlySet<string> = new Set([
  'root_chat_workdir_unavailable',
  'root_chat_default_agent_missing',
]);

const SERVER_LOCALIZED_REJECTION_CODES: ReadonlySet<string> = new Set([
  ...CONFIGURED_ASSISTANT_SEND_ERROR_CODES,
  ...ROOT_CHAT_START_ERROR_CODES,
]);

/** True when a thrown ``ApiError`` (or duck-typed error) carries one of the
 *  root-chat start refusal codes whose server sentence should be surfaced to the user. */
export const isRootChatStartError = (err: unknown): boolean => {
  if (!err || typeof err !== 'object') return false;
  const code = (err as { code?: unknown }).code;
  return typeof code === 'string' && ROOT_CHAT_START_ERROR_CODES.has(code);
};

/** Extract the server-localized message from a thrown ``ApiError`` when its
 *  machine code belongs to ``SERVER_LOCALIZED_REJECTION_CODES``. */
export const serverLocalizedRejectionMessage = (err: unknown): string | null => {
  if (!err || typeof err !== 'object') return null;
  const record = err as { code?: unknown; message?: unknown };
  const code = typeof record.code === 'string' ? record.code.trim() : '';
  if (!code || !SERVER_LOCALIZED_REJECTION_CODES.has(code)) return null;
  const message = typeof record.message === 'string' ? record.message.trim() : '';
  return message || null;
};

/** Extract a server-localized rejection ``{ code, message }`` for refusals emitted
 *  by ``_coded_error_response`` (``{ ok: false, code, message, error: { code, message } }``),
 *  preserving both the machine code and the verbatim localized sentence. */
export const parseServerLocalizedRejection = (
  data: unknown,
): { code: string; message: string } | null => {
  if (!data || typeof data !== 'object') return null;
  const record = data as Record<string, unknown>;
  const nestedError = record.error && typeof record.error === 'object'
    ? (record.error as Record<string, unknown>)
    : null;
  const code = typeof nestedError?.code === 'string'
    ? nestedError.code.trim()
    : typeof record.code === 'string'
      ? record.code.trim()
      : '';
  if (!code || !SERVER_LOCALIZED_REJECTION_CODES.has(code)) return null;
  const rawMessage = typeof nestedError?.message === 'string'
    ? nestedError.message
    : typeof record.message === 'string'
      ? record.message
      : '';
  const message = rawMessage.trim();
  return message ? { code, message } : null;
};

/** Pick the machine code + human fallback out of an error response body.
 *
 *  Accepts the legacy ``error`` shape (a bare string, or ``{ code, message }``) AND the
 *  top-level ``{ code, message }`` shape newer routes use (e.g. /api/vault/*), so callers
 *  always get a real ``ApiError.code`` to branch on instead of a generic status string.
 *
 *  Note the precedence, which is a CONTRACT for route authors: ``error`` is consulted
 *  first, and a STRING ``error`` is taken as the code — so a route that pairs a human
 *  sentence in ``error`` with the real code alongside it in a top-level ``code`` loses that
 *  code here, and its message is rendered verbatim in every locale. Routes with a machine
 *  code must nest it: ``{"error": {"code", "message"}}`` (see ``_show_page_error_response``
 *  in ``vibe/ui_server.py``). Extracted from ``handleApiError`` unchanged so that contract
 *  is directly testable — see ApiErrorParse.test.ts. */
export const selectApiErrorFields = (
  data: any,
  defaultMessage: string,
): { code: string | null; fallback: string } | null => {
  // Not ``data?.error``: a non-object JSON body (``null``) must keep THROWING here so
  // handleApiError's catch falls back to the status text, exactly as before.
  const rawErr = data.error ?? (data.code ? { code: data.code, message: data.message } : undefined);
  if (!rawErr) return null;
  const code = typeof rawErr === 'string' ? rawErr : rawErr?.code;
  const fallback = typeof rawErr === 'string' ? rawErr : rawErr?.message ?? rawErr?.code ?? defaultMessage;
  return { code: typeof code === 'string' ? code : null, fallback };
};

/** Answers to a send that prove it was refused. After any other it may have arrived. */
export const REFUSED_SEND_STATUSES: ReadonlySet<number> = new Set([400, 403, 404, 409, 422]);

/** A name of the program (`service_unavailable`), not a sentence for a person. */
export const isBareCode = (reason: string): boolean => /^[a-z0-9]+([_-][a-z0-9]+)*$/i.test(reason);

/** Which session an error response says is archived, or ``null`` if it says no such
 *  thing. The WHOLE decision — the code guard and the id lookup — so it is testable
 *  without a DOM (this repo has no DOM test environment; same reason
 *  ``selectApiErrorFields`` was extracted). ``handleApiError`` only fans the answer
 *  out to subscribers.
 *
 *  Every route that can answer ``409 session_archived`` puts the session id in the
 *  first segment after its collection: ``/api/sessions/<id>`` (PATCH), plus
 *  ``/messages`` and ``/fork`` under it, and ``/api/show-pages/<session_id>/…``
 *  (ensure / availability / access-settings / icon). One pattern therefore
 *  covers all of them, and a future session-scoped route inherits it.
 *
 *  Deliberately UNANCHORED: some callers pass a human LABEL rather than a bare
 *  path (``updateSession`` sends ``"PATCH /api/sessions/<id>"``), and that label
 *  belongs to the very route this convergence was added for. */
export const archivedConflictSessionId = (code: string | null, path: string): string | null => {
  if (code !== 'session_archived') return null;
  const match = /\/api\/(?:sessions|show-pages)\/([^/?#\s]+)/.exec(path);
  if (!match) return null;
  try {
    return decodeURIComponent(match[1]) || null;
  } catch {
    // A malformed escape must not throw inside an error handler.
    return match[1] || null;
  }
};
