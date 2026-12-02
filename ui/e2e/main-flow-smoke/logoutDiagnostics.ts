export type DiagPhase =
  | 'login'
  | 'turn_1'
  | 's3_drop'
  | 'turn_2'
  | 'reload'
  | 'turn_3_neg'
  | 'logout'
  | 'post_logout_replay';

export type AllowedHttpMethod =
  | 'GET'
  | 'POST'
  | 'PUT'
  | 'PATCH'
  | 'DELETE'
  | 'HEAD'
  | 'OPTIONS'
  | 'OTHER';

export type SanitizedSessionSubresourceTemplate =
  | '/api/sessions/:id/bootstrap'
  | '/api/sessions/:id/turn-state'
  | '/api/sessions/:id/messages'
  | '/api/sessions/:id/messages/find'
  | '/api/sessions/:id/activity'
  | '/api/sessions/:id/queue'
  | '/api/sessions/:id/queue/:msg_id'
  | '/api/sessions/:id/queue/:msg_id/send-now'
  | '/api/sessions/:id/draft'
  | '/api/sessions/:id/mark-read'
  | '/api/sessions/:id/attachments'
  | '/api/sessions/:id/cancel'
  | '/api/sessions/:id/fork'
  | '/api/sessions/:id/reset'
  | '/api/sessions/:id/archive-preview'
  | '/api/sessions/:id/other-subresource';

export type SanitizedRouteTemplate =
  | '/'
  | '/chat/:id'
  | '/auth/login'
  | '/auth/logout'
  | '/auth/callback'
  | '/oauth/authorize'
  | '/api/session'
  | '/api/csrf-token'
  | '/api/events'
  | '/api/sessions'
  | '/api/sessions/:id'
  | SanitizedSessionSubresourceTemplate
  | 'other'
  | 'unknown';

export type ReferencedRouteTemplate =
  | '/api/sessions/:id'
  | SanitizedSessionSubresourceTemplate
  | '/api/events'
  | '/api/session'
  | '/auth/login'
  | '/oauth/authorize'
  | 'unknown';

export type DiagOriginClass =
  | 'same_instance_origin'
  | 'synthetic_idp_origin'
  | 'other_loopback_origin'
  | 'external_origin'
  | 'unknown';

export type RequestFailureCategory =
  | 'access_control_checks'
  | 'aborted_or_cancelled'
  | 'network_or_connection'
  | 'timeout'
  | 'unknown';

export type PageErrorCategory =
  | 'webkit_fetch_access_control'
  | 'fetch_or_network_error'
  | 'type_error'
  | 'reference_error'
  | 'syntax_error'
  | 'dom_exception'
  | 'unknown';

export type SubresourceOutcome =
  | 'in_flight'
  | 'headers_received_body_in_flight'
  | 'completed'
  | 'redirected'
  | 'failed';

export type SubresourceRedirectHop = {
  hop_index: number;
  http_status: number;
  target_origin_class: DiagOriginClass;
};

export type SubresourceRequestRecord = {
  req_id: number;
  method: AllowedHttpMethod;
  route_template: SanitizedRouteTemplate;
  initiator_doc_id: number | 'unknown';
  started_phase: DiagPhase;
  started_event_seq: number;
  started_mono_ms: number;
  headers_received_event_seq: number | null;
  headers_received_mono_ms: number | null;
  ended_event_seq: number | null;
  ended_mono_ms: number | null;
  outcome: SubresourceOutcome;
  http_status: number | null;
  body_completed: boolean;
  redirect_target_origin_class: DiagOriginClass | null;
  redirect_hops: SubresourceRedirectHop[];
  failure_category: RequestFailureCategory | null;
  redirect_from_req_id: number | null;
};

export type PageErrorCandidateSnapshot = {
  req_id: number;
  method: AllowedHttpMethod;
  route_template: SanitizedRouteTemplate;
  initiator_doc_id: number | 'unknown';
  started_phase: DiagPhase;
  started_event_seq: number;
  started_mono_ms: number;
  headers_received_event_seq: number | null;
  headers_received_mono_ms: number | null;
  ended_event_seq: number | null;
  ended_mono_ms: number | null;
  elapsed_since_end_ms: number | null;
  state_at_pageerror: SubresourceOutcome;
  http_status: number | null;
  body_completed: boolean;
  redirect_target_origin_class: DiagOriginClass | null;
  redirect_hops: SubresourceRedirectHop[];
  failure_category: RequestFailureCategory | null;
  redirect_from_req_id: number | null;
};

export type MainDocumentCommitRecord = {
  event_seq: number;
  mono_ms: number;
  doc_id: number;
  phase: DiagPhase;
  route_template: SanitizedRouteTemplate;
  origin_class: DiagOriginClass;
};

export type MainDocumentPagehideRecord = {
  event_seq: number;
  mono_ms: number;
  doc_id: number | 'unknown';
  phase: DiagPhase;
  route_template: SanitizedRouteTemplate;
  origin_class: DiagOriginClass;
  persisted: boolean;
};

export type PageErrorDiagSnapshot = {
  page_error_index: number;
  event_seq: number;
  mono_ms: number;
  phase: DiagPhase;
  doc_id: number | 'unknown';
  page_route_template: SanitizedRouteTemplate;
  error_category: PageErrorCategory;
  referenced_route_template: ReferencedRouteTemplate;
  has_stack: boolean;
  candidate_window_ms: 500;
  candidate_capture_status: 'captured' | 'unknown_initiator_doc';
  causation_claimed: false;
  candidate_count: number;
  candidates: PageErrorCandidateSnapshot[];
  relative_to_old_doc_pagehide: 'before' | 'after' | 'unknown';
  relative_to_next_main_document_commit: 'before' | 'after' | 'unknown';
};

export type LogoutSubresourceDiagSummary = {
  logout_started_event_seq: number | 'unknown';
  logout_started_mono_ms: number | 'unknown';
  logout_old_doc_id: number | 'unknown';
  old_doc_pagehide: MainDocumentPagehideRecord | 'unknown';
  next_main_document_commit: MainDocumentCommitRecord | 'unknown';
  old_doc_pagehide_vs_next_commit: 'pagehide_before_next_commit' | 'pagehide_after_next_commit' | 'unknown';
  main_document_commits: MainDocumentCommitRecord[];
  main_document_pagehides: MainDocumentPagehideRecord[];
  logout_doc_subresource_requests: Array<SubresourceRequestRecord & { started_before_logout: boolean | 'unknown' }>;
  page_error_snapshots: PageErrorDiagSnapshot[];
};

export const PAGE_ERROR_CANDIDATE_WINDOW_MS = 500 as const;

const ALLOWED_METHODS: ReadonlySet<string> = new Set([
  'GET',
  'POST',
  'PUT',
  'PATCH',
  'DELETE',
  'HEAD',
  'OPTIONS',
]);

const ALLOWED_SESSION_SUBRESOURCES: ReadonlyMap<string, SanitizedSessionSubresourceTemplate> = new Map([
  ['bootstrap', '/api/sessions/:id/bootstrap'],
  ['turn-state', '/api/sessions/:id/turn-state'],
  ['messages', '/api/sessions/:id/messages'],
  ['activity', '/api/sessions/:id/activity'],
  ['queue', '/api/sessions/:id/queue'],
  ['draft', '/api/sessions/:id/draft'],
  ['mark-read', '/api/sessions/:id/mark-read'],
  ['attachments', '/api/sessions/:id/attachments'],
  ['cancel', '/api/sessions/:id/cancel'],
  ['fork', '/api/sessions/:id/fork'],
  ['reset', '/api/sessions/:id/reset'],
  ['archive-preview', '/api/sessions/:id/archive-preview'],
]);

export function sanitizeHttpMethod(rawMethod: string): AllowedHttpMethod {
  const upper = rawMethod.toUpperCase();
  return ALLOWED_METHODS.has(upper) ? (upper as AllowedHttpMethod) : 'OTHER';
}

export function sanitizePathnameTemplate(pathname: string): SanitizedRouteTemplate {
  if (pathname === '/') return '/';
  if (/^\/chat\/[^/]+$/.test(pathname)) return '/chat/:id';
  if (pathname === '/auth/login') return '/auth/login';
  if (pathname === '/auth/logout') return '/auth/logout';
  if (pathname === '/auth/callback') return '/auth/callback';
  if (pathname === '/oauth/authorize') return '/oauth/authorize';
  if (pathname === '/api/session') return '/api/session';
  if (pathname === '/api/csrf-token') return '/api/csrf-token';
  if (pathname === '/api/events') return '/api/events';
  if (pathname === '/api/sessions') return '/api/sessions';
  if (/^\/api\/sessions\/[^/]+$/.test(pathname)) return '/api/sessions/:id';
  if (/^\/api\/sessions\/[^/]+\/messages\/find$/.test(pathname)) return '/api/sessions/:id/messages/find';
  if (/^\/api\/sessions\/[^/]+\/queue\/[^/]+\/send-now$/.test(pathname)) {
    return '/api/sessions/:id/queue/:msg_id/send-now';
  }
  if (/^\/api\/sessions\/[^/]+\/queue\/[^/]+$/.test(pathname)) return '/api/sessions/:id/queue/:msg_id';
  const subMatch = /^\/api\/sessions\/[^/]+\/([^/]+)$/.exec(pathname);
  if (subMatch) {
    return ALLOWED_SESSION_SUBRESOURCES.get(subMatch[1]) ?? '/api/sessions/:id/other-subresource';
  }
  if (/^\/api\/sessions\/[^/]+\/.+$/.test(pathname)) return '/api/sessions/:id/other-subresource';
  return 'other';
}

export function sanitizeRouteTemplate(rawUrl: string): SanitizedRouteTemplate {
  let pathname: string;
  try {
    pathname = new URL(rawUrl).pathname;
  } catch {
    return 'unknown';
  }
  return sanitizePathnameTemplate(pathname);
}

export function isSessionSubresourceTemplate(routeTemplate: SanitizedRouteTemplate): boolean {
  return routeTemplate.startsWith('/api/sessions/:id/');
}

export function classifyOriginClass(
  rawUrl: string,
  instanceOrigin: string,
  idpOrigin: string,
): DiagOriginClass {
  let parsed: URL;
  try {
    parsed = new URL(rawUrl);
  } catch {
    return 'unknown';
  }
  const normalized = parsed.origin.toLowerCase();
  if (normalized === instanceOrigin.toLowerCase()) return 'same_instance_origin';
  if (idpOrigin && normalized === idpOrigin.toLowerCase()) return 'synthetic_idp_origin';
  const host = parsed.hostname.toLowerCase();
  if (host === '127.0.0.1' || host === '::1' || host === '[::1]' || host === 'localhost' || host.endsWith('.localhost')) {
    return 'other_loopback_origin';
  }
  return 'external_origin';
}

export function classifyRedirectLocationOriginClass(
  rawLocation: string | undefined,
  baseUrl: string,
  instanceOrigin: string,
  idpOrigin: string,
): DiagOriginClass {
  if (!rawLocation) return 'unknown';
  try {
    const resolved = new URL(rawLocation, baseUrl);
    return classifyOriginClass(resolved.toString(), instanceOrigin, idpOrigin);
  } catch {
    return 'unknown';
  }
}

export function classifyRequestFailure(errorText: string | undefined): RequestFailureCategory {
  if (!errorText) return 'unknown';
  if (/access control/i.test(errorText)) return 'access_control_checks';
  if (/abort|cancel/i.test(errorText)) return 'aborted_or_cancelled';
  if (/timeout|timed out/i.test(errorText)) return 'timeout';
  if (/network|connection|reset|closed|socket|tls|ssl|load failed/i.test(errorText)) {
    return 'network_or_connection';
  }
  return 'unknown';
}

export function classifyPageErrorCategory(name: string, message: string): PageErrorCategory {
  const combined = `${name} ${message}`;
  if (name === 'Fetch API cannot load https' || /due to access control checks/i.test(combined)) {
    return 'webkit_fetch_access_control';
  }
  if (/fetch|network|load failed/i.test(combined)) return 'fetch_or_network_error';
  if (name === 'TypeError') return 'type_error';
  if (name === 'ReferenceError') return 'reference_error';
  if (name === 'SyntaxError') return 'syntax_error';
  if (name === 'DOMException') return 'dom_exception';
  return 'unknown';
}

export function classifyReferencedRoute(message: string): ReferencedRouteTemplate {
  if (/\/api\/sessions\/[^/\s?]+\/messages\/find(?:\?|\s|$|\.)/.test(message)) {
    return '/api/sessions/:id/messages/find';
  }
  if (/\/api\/sessions\/[^/\s?]+\/queue\/[^/\s?]+\/send-now(?:\?|\s|$|\.)/.test(message)) {
    return '/api/sessions/:id/queue/:msg_id/send-now';
  }
  if (/\/api\/sessions\/[^/\s?]+\/queue\/[^/\s?]+(?:\?|\s|$|\.)/.test(message)) {
    return '/api/sessions/:id/queue/:msg_id';
  }
  const subMatch = /\/api\/sessions\/[^/\s?]+\/([^/\s?.]+)(?:\?|\s|$|\.)/.exec(message);
  if (subMatch) {
    return ALLOWED_SESSION_SUBRESOURCES.get(subMatch[1]) ?? '/api/sessions/:id/other-subresource';
  }
  if (/\/api\/sessions\/[^/\s?]+\//.test(message)) return '/api/sessions/:id/other-subresource';
  if (/\/api\/sessions\/[^/\s?]+(?:\s|$|\.)/.test(message)) return '/api/sessions/:id';
  if (/\/api\/events(?:\b|$)/.test(message)) return '/api/events';
  if (/\/api\/session(?:\s|$|\.)/.test(message)) return '/api/session';
  if (/\/auth\/login(?:\?|\s|$|\.)/.test(message)) return '/auth/login';
  if (/\/oauth\/authorize(?:\?|\s|$|\.)/.test(message)) return '/oauth/authorize';
  return 'unknown';
}

function defaultMonotonicMs(): () => number {
  const startNs = process.hrtime.bigint();
  return () => Math.floor(Number(process.hrtime.bigint() - startNs) / 1_000_000);
}

type StoredPageErrorSnapshot = Omit<
  PageErrorDiagSnapshot,
  'relative_to_old_doc_pagehide' | 'relative_to_next_main_document_commit'
>;

export class LogoutSubresourceDiagnostics {
  private readonly instanceOrigin: string;
  private readonly idpOrigin: string;
  private readonly nowMonoMs: () => number;
  private eventSeq = 0;
  private nextDocId = 0;
  private currentDocId: number | 'unknown' = 'unknown';
  private readonly docKeyToId = new Map<string, number>();
  private readonly commits: MainDocumentCommitRecord[] = [];
  private readonly pagehides: MainDocumentPagehideRecord[] = [];
  private readonly requests: SubresourceRequestRecord[] = [];
  private readonly requestByKey = new Map<object, SubresourceRequestRecord>();
  private readonly parentKeyByKey = new Map<object, object>();
  private readonly pageErrorSnapshots: StoredPageErrorSnapshot[] = [];
  private logoutStartedEventSeq: number | 'unknown' = 'unknown';
  private logoutStartedMonoMs: number | 'unknown' = 'unknown';
  private logoutOldDocId: number | 'unknown' = 'unknown';

  constructor(options: {
    instanceOrigin: string;
    idpOrigin: string;
    nowMonoMs?: () => number;
  }) {
    this.instanceOrigin = options.instanceOrigin;
    this.idpOrigin = options.idpOrigin;
    this.nowMonoMs = options.nowMonoMs ?? defaultMonotonicMs();
  }

  private nextSeq(): number {
    this.eventSeq += 1;
    return this.eventSeq;
  }

  currentMainDocumentId(): number | 'unknown' {
    return this.currentDocId;
  }

  recordMainDocumentCommit(options: {
    docKey: string;
    pathname: string;
    origin: string;
    phase: DiagPhase;
  }): MainDocumentCommitRecord {
    const existing = this.docKeyToId.get(options.docKey);
    const docId = existing ?? (this.nextDocId += 1);
    if (existing === undefined) {
      this.docKeyToId.set(options.docKey, docId);
    }
    this.currentDocId = docId;
    const record: MainDocumentCommitRecord = {
      event_seq: this.nextSeq(),
      mono_ms: this.nowMonoMs(),
      doc_id: docId,
      phase: options.phase,
      route_template: sanitizePathnameTemplate(options.pathname),
      origin_class: options.origin
        ? classifyOriginClass(`${options.origin}/`, this.instanceOrigin, this.idpOrigin)
        : 'unknown',
    };
    this.commits.push(record);
    return record;
  }

  recordMainDocumentPagehide(options: {
    docKey: string;
    pathname: string;
    origin: string;
    persisted: boolean;
    phase: DiagPhase;
  }): MainDocumentPagehideRecord {
    const docId: number | 'unknown' = this.docKeyToId.get(options.docKey) ?? 'unknown';
    const record: MainDocumentPagehideRecord = {
      event_seq: this.nextSeq(),
      mono_ms: this.nowMonoMs(),
      doc_id: docId,
      phase: options.phase,
      route_template: sanitizePathnameTemplate(options.pathname),
      origin_class: options.origin
        ? classifyOriginClass(`${options.origin}/`, this.instanceOrigin, this.idpOrigin)
        : 'unknown',
      persisted: Boolean(options.persisted),
    };
    this.pagehides.push(record);
    return record;
  }

  markLogoutStarted(): void {
    this.logoutStartedEventSeq = this.nextSeq();
    this.logoutStartedMonoMs = this.nowMonoMs();
    this.logoutOldDocId = this.currentDocId;
  }

  recordRequestStart(options: {
    requestKey: object;
    method: string;
    rawUrl: string;
    phase: DiagPhase;
    redirectedFromKey?: object | null;
    initiatorDocId?: number | 'unknown';
  }): SubresourceRequestRecord | null {
    const parentRec = options.redirectedFromKey
      ? (this.requestByKey.get(options.redirectedFromKey) ?? null)
      : null;

    let parsed: URL;
    try {
      parsed = new URL(options.rawUrl);
    } catch {
      return null;
    }
    const routeTemplate = sanitizePathnameTemplate(parsed.pathname);
    const isSameOriginSubresource =
      parsed.origin.toLowerCase() === this.instanceOrigin.toLowerCase()
      && isSessionSubresourceTemplate(routeTemplate);

    if (!isSameOriginSubresource && parentRec === null) {
      return null;
    }

    const initiatorDocId =
      parentRec !== null
        ? parentRec.initiator_doc_id
        : (options.initiatorDocId ?? this.currentDocId);

    const record: SubresourceRequestRecord = {
      req_id: this.requests.length + 1,
      method: sanitizeHttpMethod(options.method),
      route_template: routeTemplate,
      initiator_doc_id: initiatorDocId,
      started_phase: options.phase,
      started_event_seq: this.nextSeq(),
      started_mono_ms: this.nowMonoMs(),
      headers_received_event_seq: null,
      headers_received_mono_ms: null,
      ended_event_seq: null,
      ended_mono_ms: null,
      outcome: 'in_flight',
      http_status: null,
      body_completed: false,
      redirect_target_origin_class: null,
      redirect_hops: [],
      failure_category: null,
      redirect_from_req_id: parentRec ? parentRec.req_id : null,
    };
    this.requests.push(record);
    this.requestByKey.set(options.requestKey, record);
    if (options.redirectedFromKey && parentRec !== null) {
      this.parentKeyByKey.set(options.requestKey, options.redirectedFromKey);
      const childOriginClass = classifyOriginClass(options.rawUrl, this.instanceOrigin, this.idpOrigin);
      if (parentRec.redirect_target_origin_class === null || parentRec.redirect_target_origin_class === 'unknown') {
        parentRec.redirect_target_origin_class = childOriginClass;
      }
      const rootRec = this.rootRecordFor(options.requestKey, parentRec);
      const lastHop = rootRec.redirect_hops[rootRec.redirect_hops.length - 1];
      if (lastHop && lastHop.target_origin_class === 'unknown') {
        lastHop.target_origin_class = childOriginClass;
      }
      if (rootRec.redirect_target_origin_class === null || rootRec.redirect_target_origin_class === 'unknown') {
        rootRec.redirect_target_origin_class = childOriginClass;
      }
    }
    return record;
  }

  private rootRecordFor(requestKey: object, fallback: SubresourceRequestRecord): SubresourceRequestRecord {
    let cur = requestKey;
    const seen = new Set<object>([cur]);
    while (this.parentKeyByKey.has(cur)) {
      const parent = this.parentKeyByKey.get(cur)!;
      if (seen.has(parent)) break;
      seen.add(parent);
      cur = parent;
    }
    return this.requestByKey.get(cur) ?? fallback;
  }

  recordResponseHeaders(options: {
    requestKey: object;
    status: number;
    rawUrl: string;
    rawLocationHeader?: string;
  }): void {
    const rec = this.requestByKey.get(options.requestKey);
    if (!rec) return;
    rec.headers_received_event_seq = this.nextSeq();
    rec.headers_received_mono_ms = this.nowMonoMs();
    rec.http_status = options.status;
    // Receiving HTTP headers does NOT prove the response body finished downloading.
    if (rec.outcome === 'in_flight') {
      rec.outcome = 'headers_received_body_in_flight';
    }
    if (options.status >= 300 && options.status < 400) {
      const targetOriginClass = classifyRedirectLocationOriginClass(
        options.rawLocationHeader,
        options.rawUrl,
        this.instanceOrigin,
        this.idpOrigin,
      );
      rec.redirect_target_origin_class = targetOriginClass;
      const rootRec = this.rootRecordFor(options.requestKey, rec);
      rootRec.redirect_hops.push({
        hop_index: rootRec.redirect_hops.length + 1,
        http_status: options.status,
        target_origin_class: targetOriginClass,
      });
      if (rootRec !== rec) {
        rootRec.redirect_target_origin_class = targetOriginClass;
      }
    }
  }

  recordRequestFinished(requestKey: object): void {
    const rec = this.requestByKey.get(requestKey);
    if (!rec) return;
    rec.ended_event_seq = this.nextSeq();
    rec.ended_mono_ms = this.nowMonoMs();
    if (rec.outcome === 'failed') return;
    if (rec.http_status !== null && rec.http_status >= 300 && rec.http_status < 400) {
      rec.outcome = 'redirected';
      rec.body_completed = false;
      return;
    }
    rec.outcome = 'completed';
    rec.body_completed = true;
  }

  recordRequestFailed(requestKey: object, errorText: string | undefined): void {
    const rec = this.requestByKey.get(requestKey);
    if (!rec) return;
    rec.ended_event_seq = this.nextSeq();
    rec.ended_mono_ms = this.nowMonoMs();
    rec.outcome = 'failed';
    rec.body_completed = false;
    rec.failure_category = classifyRequestFailure(errorText);
  }

  recordPageError(options: {
    phase: DiagPhase;
    rawPageUrl: string;
    errorName: string;
    errorMessage: string;
    errorStack?: string;
    docId?: number | 'unknown';
  }): StoredPageErrorSnapshot {
    const seq = this.nextSeq();
    const errorMonoMs = this.nowMonoMs();
    const docId = options.docId ?? this.currentDocId;
    const candidates: PageErrorCandidateSnapshot[] = [];

    if (docId !== 'unknown') {
      for (const rec of this.requests) {
        if (rec.initiator_doc_id !== docId) continue;
        const isInFlight = rec.ended_mono_ms === null;
        let elapsedSinceEndMs: number | null = null;
        if (!isInFlight && rec.ended_mono_ms !== null) {
          elapsedSinceEndMs = errorMonoMs - rec.ended_mono_ms;
          if (elapsedSinceEndMs < 0 || elapsedSinceEndMs > PAGE_ERROR_CANDIDATE_WINDOW_MS) {
            continue;
          }
        }
        candidates.push({
          req_id: rec.req_id,
          method: rec.method,
          route_template: rec.route_template,
          initiator_doc_id: rec.initiator_doc_id,
          started_phase: rec.started_phase,
          started_event_seq: rec.started_event_seq,
          started_mono_ms: rec.started_mono_ms,
          headers_received_event_seq: rec.headers_received_event_seq,
          headers_received_mono_ms: rec.headers_received_mono_ms,
          ended_event_seq: rec.ended_event_seq,
          ended_mono_ms: rec.ended_mono_ms,
          elapsed_since_end_ms: elapsedSinceEndMs,
          state_at_pageerror: rec.outcome,
          http_status: rec.http_status,
          body_completed: rec.body_completed,
          redirect_target_origin_class: rec.redirect_target_origin_class,
          redirect_hops: rec.redirect_hops.map((hop) => ({ ...hop })),
          failure_category: rec.failure_category,
          redirect_from_req_id: rec.redirect_from_req_id,
        });
      }
    }

    const snapshot: StoredPageErrorSnapshot = {
      page_error_index: this.pageErrorSnapshots.length + 1,
      event_seq: seq,
      mono_ms: errorMonoMs,
      phase: options.phase,
      doc_id: docId,
      page_route_template: sanitizeRouteTemplate(options.rawPageUrl),
      error_category: classifyPageErrorCategory(options.errorName, options.errorMessage),
      referenced_route_template: classifyReferencedRoute(options.errorMessage),
      has_stack: Boolean(options.errorStack && options.errorStack.includes('    at ')),
      candidate_window_ms: PAGE_ERROR_CANDIDATE_WINDOW_MS,
      candidate_capture_status: docId === 'unknown' ? 'unknown_initiator_doc' : 'captured',
      causation_claimed: false,
      candidate_count: candidates.length,
      candidates,
    };
    this.pageErrorSnapshots.push(snapshot);
    return snapshot;
  }

  buildSnapshot(): LogoutSubresourceDiagSummary {
    const oldDocId = this.logoutOldDocId;
    const oldDocPagehide: MainDocumentPagehideRecord | 'unknown' =
      oldDocId === 'unknown'
        ? 'unknown'
        : (this.pagehides.find((ev) => ev.doc_id === oldDocId) ?? 'unknown');
    const nextMainCommit: MainDocumentCommitRecord | 'unknown' =
      oldDocId === 'unknown'
        ? 'unknown'
        : (this.commits.find((ev) => ev.doc_id > oldDocId) ?? 'unknown');

    let pagehideVsNextCommit: 'pagehide_before_next_commit' | 'pagehide_after_next_commit' | 'unknown' = 'unknown';
    if (oldDocPagehide !== 'unknown' && nextMainCommit !== 'unknown') {
      pagehideVsNextCommit =
        oldDocPagehide.event_seq < nextMainCommit.event_seq
          ? 'pagehide_before_next_commit'
          : 'pagehide_after_next_commit';
    }

    const compareEventSeq = (
      a: number,
      target: { event_seq: number } | 'unknown',
    ): 'before' | 'after' | 'unknown' => {
      if (target === 'unknown') return 'unknown';
      return a < target.event_seq ? 'before' : 'after';
    };

    const logoutDocRequests = this.requests
      .filter((rec) => {
        if (oldDocId !== 'unknown') {
          return rec.initiator_doc_id === oldDocId;
        }
        return (
          rec.started_phase === 'logout'
          || rec.ended_mono_ms === null
          || (this.logoutStartedMonoMs !== 'unknown' && rec.ended_mono_ms >= this.logoutStartedMonoMs)
        );
      })
      .map((rec) => ({
        ...rec,
        redirect_hops: rec.redirect_hops.map((hop) => ({ ...hop })),
        started_before_logout:
          this.logoutStartedEventSeq === 'unknown'
            ? ('unknown' as const)
            : rec.started_event_seq < this.logoutStartedEventSeq,
      }));

    return {
      logout_started_event_seq: this.logoutStartedEventSeq,
      logout_started_mono_ms: this.logoutStartedMonoMs,
      logout_old_doc_id: oldDocId,
      old_doc_pagehide: oldDocPagehide === 'unknown' ? 'unknown' : { ...oldDocPagehide },
      next_main_document_commit: nextMainCommit === 'unknown' ? 'unknown' : { ...nextMainCommit },
      old_doc_pagehide_vs_next_commit: pagehideVsNextCommit,
      main_document_commits: this.commits.map((c) => ({ ...c })),
      main_document_pagehides: this.pagehides.map((p) => ({ ...p })),
      logout_doc_subresource_requests: logoutDocRequests,
      page_error_snapshots: this.pageErrorSnapshots.map((snap) => ({
        ...snap,
        candidates: snap.candidates.map((c) => ({
          ...c,
          redirect_hops: c.redirect_hops.map((hop) => ({ ...hop })),
        })),
        relative_to_old_doc_pagehide: compareEventSeq(snap.event_seq, oldDocPagehide),
        relative_to_next_main_document_commit: compareEventSeq(snap.event_seq, nextMainCommit),
      })),
    };
  }
}
