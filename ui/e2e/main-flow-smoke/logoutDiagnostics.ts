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

export type EventDocumentAttributionStatus =
  | 'single_document_only'
  | 'observed_live_doc_only'
  | 'ambiguous_document'
  | 'unknown';

export type CandidateSource =
  | 'current_live_doc'
  | 'previous_doc_possible_late'
  | 'new_doc'
  | 'unattributed';

export type ObservedArrivalRelation = 'arrived_before' | 'arrived_after' | 'unknown';

export type SubresourceRedirectHop = {
  hop_index: number;
  http_status: number;
  target_origin_class: DiagOriginClass;
};

export type SubresourceRequestRecord = {
  req_id: number;
  method: AllowedHttpMethod;
  route_template: SanitizedRouteTemplate;
  observed_live_doc_id: number | 'unknown';
  previous_nav_doc_id: number | 'unknown';
  event_doc_attribution: EventDocumentAttributionStatus;
  transition_new_doc_id: number | 'unknown';
  started_phase: DiagPhase;
  started_observed_seq: number;
  started_observed_mono_ms: number;
  headers_observed_seq: number | null;
  headers_observed_mono_ms: number | null;
  ended_observed_seq: number | null;
  ended_observed_mono_ms: number | null;
  outcome: SubresourceOutcome;
  http_status: number | null;
  body_completed: boolean;
  redirect_target_origin_class: DiagOriginClass | null;
  redirect_hops: SubresourceRedirectHop[];
  failure_category: RequestFailureCategory | null;
  redirect_from_req_id: number | null;
};

export type PageErrorCandidateSnapshot = {
  candidate_source: CandidateSource;
  req_id: number;
  method: AllowedHttpMethod;
  route_template: SanitizedRouteTemplate;
  observed_live_doc_id: number | 'unknown';
  event_doc_attribution: EventDocumentAttributionStatus;
  started_phase: DiagPhase;
  started_observed_seq: number;
  started_observed_mono_ms: number;
  headers_observed_seq: number | null;
  headers_observed_mono_ms: number | null;
  ended_observed_seq: number | null;
  ended_observed_mono_ms: number | null;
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
  observed_arrival_seq: number;
  observed_mono_ms: number;
  doc_id: number;
  phase: DiagPhase;
  route_template: SanitizedRouteTemplate;
  origin_class: DiagOriginClass;
};

export type MainDocumentPagehideRecord = {
  observed_arrival_seq: number;
  observed_mono_ms: number;
  doc_id: number | 'unknown';
  phase: DiagPhase;
  route_template: SanitizedRouteTemplate;
  origin_class: DiagOriginClass;
  persisted: boolean;
};

export type PageErrorDiagSnapshot = {
  page_error_index: number;
  observed_arrival_seq: number;
  observed_mono_ms: number;
  phase: DiagPhase;
  observed_live_doc_id: number | 'unknown';
  previous_nav_doc_id: number | 'unknown';
  event_doc_attribution: EventDocumentAttributionStatus;
  transition_new_doc_id: number | 'unknown';
  page_route_template: SanitizedRouteTemplate;
  error_category: PageErrorCategory;
  referenced_route_template: ReferencedRouteTemplate;
  has_stack: boolean;
  candidate_window_ms: 500;
  causation_claimed: false;
  candidate_count: number;
  candidate_counts_by_source: Record<CandidateSource, number>;
  candidates: PageErrorCandidateSnapshot[];
  observed_arrival_vs_old_doc_pagehide: ObservedArrivalRelation;
  observed_arrival_vs_next_main_document_commit: ObservedArrivalRelation;
};

export type LogoutSubresourceDiagSummary = {
  ordering_basis: 'node_observed_arrival_order_not_browser_causality';
  logout_started_observed_seq: number | 'unknown';
  logout_started_observed_mono_ms: number | 'unknown';
  logout_old_doc_id: number | 'unknown';
  old_doc_pagehide: MainDocumentPagehideRecord | 'unknown';
  next_main_document_commit: MainDocumentCommitRecord | 'unknown';
  observed_arrival_old_doc_pagehide_vs_next_commit:
    | 'pagehide_arrived_before_next_commit'
    | 'pagehide_arrived_after_next_commit'
    | 'unknown';
  main_document_commits: MainDocumentCommitRecord[];
  main_document_pagehides: MainDocumentPagehideRecord[];
  logout_doc_subresource_requests: Array<SubresourceRequestRecord & { started_before_logout: boolean | 'unknown' }>;
  page_error_snapshots: PageErrorDiagSnapshot[];
};

export const PAGE_ERROR_CANDIDATE_WINDOW_MS = 500 as const;

const HTTP_REDIRECT_STATUSES: ReadonlySet<number> = new Set([301, 302, 303, 307, 308]);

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

export function isHttpRedirectStatus(status: number): boolean {
  return HTTP_REDIRECT_STATUSES.has(status);
}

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

export type PostLogoutBrowserWsOutcome = 'passed' | 'passed_document_replaced' | 'failed';

export function evaluatePostLogoutBrowserWsOutcome(options: {
  sockets: readonly { closed: boolean }[];
  pageUrl: string;
  idpOrigin: string;
}): PostLogoutBrowserWsOutcome {
  if (options.sockets.every((s) => s.closed)) return 'passed';
  try {
    if (options.idpOrigin && new URL(options.pageUrl).origin === options.idpOrigin) {
      return 'passed_document_replaced';
    }
  } catch {
    // Unparseable page URL stays failed.
  }
  return 'failed';
}

export function sanitizeNetError(errorText: string | undefined): string {
  if (!errorText) return 'unknown';
  const match = /\b(net::ERR_[A-Z0-9_]+)\b/.exec(errorText);
  if (match) return match[1];
  return classifyRequestFailure(errorText);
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
  'observed_arrival_vs_old_doc_pagehide' | 'observed_arrival_vs_next_main_document_commit'
>;

export class LogoutSubresourceDiagnostics {
  private readonly instanceOrigin: string;
  private readonly idpOrigin: string;
  private readonly nowMonoMs: () => number;
  private observedSeq = 0;
  private nextDocId = 0;
  private latestCommittedDocId: number | 'unknown' = 'unknown';
  private observedLiveDocId: number | 'unknown' = 'unknown';
  private previousNavDocId: number | 'unknown' = 'unknown';
  private mainNavStartCount = 0;
  private transitionActive = false;
  private transitionNewDocId: number | 'unknown' = 'unknown';
  private readonly docKeyToId = new Map<string, number>();
  private readonly pagehiddenDocIds = new Set<number>();
  private readonly commits: MainDocumentCommitRecord[] = [];
  private readonly pagehides: MainDocumentPagehideRecord[] = [];
  private readonly requests: SubresourceRequestRecord[] = [];
  private readonly requestByKey = new Map<object, SubresourceRequestRecord>();
  private readonly parentKeyByKey = new Map<object, object>();
  private readonly pageErrorSnapshots: StoredPageErrorSnapshot[] = [];
  private logoutStartedObservedSeq: number | 'unknown' = 'unknown';
  private logoutStartedObservedMonoMs: number | 'unknown' = 'unknown';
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

  private nextObservedSeq(): number {
    this.observedSeq += 1;
    return this.observedSeq;
  }

  private enterNavigationTransition(oldDocHint?: number | 'unknown'): void {
    const resolvedOld: number | 'unknown' =
      oldDocHint !== undefined && oldDocHint !== 'unknown'
        ? oldDocHint
        : this.observedLiveDocId !== 'unknown'
          ? this.observedLiveDocId
          : this.transitionActive && this.previousNavDocId !== 'unknown'
            ? this.previousNavDocId
            : this.latestCommittedDocId;
    this.transitionActive = true;
    this.previousNavDocId = resolvedOld;
    this.observedLiveDocId = 'unknown';
  }

  private resolveCurrentDocContext(): {
    observedLiveDocId: number | 'unknown';
    previousNavDocId: number | 'unknown';
    eventDocAttribution: EventDocumentAttributionStatus;
    transitionNewDocId: number | 'unknown';
  } {
    if (!this.transitionActive && this.observedLiveDocId !== 'unknown') {
      // Only when literally one main document has ever existed on this Page is event source unique.
      // After any prior navigation, confirming the live page identifies `observed_live_doc_id`
      // (`observed_live_doc_only`), NOT the source of an independently delivered Playwright event.
      const attribution: EventDocumentAttributionStatus =
        this.previousNavDocId === 'unknown' && this.commits.length === 1 && this.mainNavStartCount <= 1
          ? 'single_document_only'
          : 'observed_live_doc_only';
      return {
        observedLiveDocId: this.observedLiveDocId,
        previousNavDocId: this.previousNavDocId,
        eventDocAttribution: attribution,
        transitionNewDocId: 'unknown',
      };
    }
    if (this.transitionActive) {
      return {
        observedLiveDocId: 'unknown',
        previousNavDocId: this.previousNavDocId,
        eventDocAttribution: 'ambiguous_document',
        transitionNewDocId: this.transitionNewDocId,
      };
    }
    return {
      observedLiveDocId: 'unknown',
      previousNavDocId: this.previousNavDocId,
      eventDocAttribution: 'unknown',
      transitionNewDocId: 'unknown',
    };
  }

  private classifyCandidateSource(
    rec: SubresourceRequestRecord,
    docContext: ReturnType<LogoutSubresourceDiagnostics['resolveCurrentDocContext']>,
  ): CandidateSource | null {
    if (docContext.observedLiveDocId !== 'unknown' && rec.observed_live_doc_id === docContext.observedLiveDocId) {
      return 'current_live_doc';
    }
    if (docContext.previousNavDocId !== 'unknown' && rec.observed_live_doc_id === docContext.previousNavDocId) {
      return 'previous_doc_possible_late';
    }
    if (docContext.transitionNewDocId !== 'unknown' && rec.observed_live_doc_id === docContext.transitionNewDocId) {
      return 'new_doc';
    }
    if (rec.observed_live_doc_id === 'unknown') {
      if (
        (docContext.observedLiveDocId !== 'unknown' && rec.transition_new_doc_id === docContext.observedLiveDocId)
        || (docContext.transitionNewDocId !== 'unknown' && rec.transition_new_doc_id === docContext.transitionNewDocId)
        || (
          docContext.previousNavDocId !== 'unknown'
          && (
            rec.previous_nav_doc_id === docContext.previousNavDocId
            || rec.transition_new_doc_id === docContext.previousNavDocId
          )
        )
        || (docContext.previousNavDocId === 'unknown' && rec.previous_nav_doc_id === 'unknown')
      ) {
        return 'unattributed';
      }
    }
    return null;
  }

  /**
   * Call when a real main-frame document navigation request starts (`req.isNavigationRequest()`).
   * Immediately opens a cross-navigation ambiguity window so neither early new-doc requests
   * (arriving before commit RPC) nor late old-doc errors (arriving after commit RPC) are misattributed.
   */
  recordMainFrameNavigationStart(): void {
    this.mainNavStartCount += 1;
    if (this.commits.length >= 1 || this.mainNavStartCount >= 2) {
      this.enterNavigationTransition();
      this.transitionNewDocId = 'unknown';
    }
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
    const previousLatest = this.latestCommittedDocId;
    this.latestCommittedDocId = docId;

    if (this.commits.length === 0 && !this.transitionActive && this.mainNavStartCount <= 1) {
      this.observedLiveDocId = docId;
    } else {
      const oldHint =
        this.observedLiveDocId !== 'unknown' && this.observedLiveDocId !== docId
          ? this.observedLiveDocId
          : previousLatest !== 'unknown' && previousLatest !== docId
            ? previousLatest
            : undefined;
      this.enterNavigationTransition(oldHint);
      this.transitionNewDocId = docId;
    }

    const record: MainDocumentCommitRecord = {
      observed_arrival_seq: this.nextObservedSeq(),
      observed_mono_ms: this.nowMonoMs(),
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
    if (docId !== 'unknown') {
      this.pagehiddenDocIds.add(docId);
    }
    // A late pagehide from an older document must not clobber an already-confirmed newer live document.
    const isLateSupersededPagehide =
      docId !== 'unknown'
      && !this.transitionActive
      && this.observedLiveDocId !== 'unknown'
      && docId !== this.observedLiveDocId;
    if (!isLateSupersededPagehide) {
      this.enterNavigationTransition(docId);
    }
    const record: MainDocumentPagehideRecord = {
      observed_arrival_seq: this.nextObservedSeq(),
      observed_mono_ms: this.nowMonoMs(),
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

  /**
   * Record which main document is live right now (`observed_live_doc_id`) after navigation.
   * Preserves `previous_nav_doc_id` for the most recent navigation so late previous-doc
   * requests/errors remain visible as `previous_doc_possible_late`. Never proves the source
   * of subsequent independently delivered Playwright events.
   */
  confirmActiveMainDocument(liveDocKey: string | null | undefined): number | 'unknown' {
    if (!liveDocKey) return 'unknown';
    const docId = this.docKeyToId.get(liveDocKey);
    if (docId === undefined) return 'unknown';
    if (docId !== this.latestCommittedDocId) return 'unknown';
    if (this.pagehiddenDocIds.has(docId)) return 'unknown';
    if (this.transitionActive && docId === this.previousNavDocId) return 'unknown';
    this.observedLiveDocId = docId;
    this.transitionActive = false;
    this.transitionNewDocId = 'unknown';
    return docId;
  }

  markLogoutStarted(liveDocKey?: string | null): void {
    this.logoutStartedObservedSeq = this.nextObservedSeq();
    this.logoutStartedObservedMonoMs = this.nowMonoMs();
    if (liveDocKey) {
      const resolved = this.docKeyToId.get(liveDocKey);
      if (resolved !== undefined) {
        this.logoutOldDocId = resolved;
        this.confirmActiveMainDocument(liveDocKey);
        return;
      }
    }
    this.logoutOldDocId = this.observedLiveDocId;
  }

  recordRequestStart(options: {
    requestKey: object;
    method: string;
    rawUrl: string;
    phase: DiagPhase;
    isNavigationRequest?: boolean;
    redirectedFromKey?: object | null;
  }): SubresourceRequestRecord | null {
    if (options.isNavigationRequest) {
      this.recordMainFrameNavigationStart();
    }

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
      !options.isNavigationRequest
      && parsed.origin.toLowerCase() === this.instanceOrigin.toLowerCase()
      && isSessionSubresourceTemplate(routeTemplate);

    if (!isSameOriginSubresource && parentRec === null) {
      return null;
    }

    const docContext =
      parentRec !== null
        ? {
            observedLiveDocId: parentRec.observed_live_doc_id,
            previousNavDocId: parentRec.previous_nav_doc_id,
            eventDocAttribution: parentRec.event_doc_attribution,
            transitionNewDocId: parentRec.transition_new_doc_id,
          }
        : this.resolveCurrentDocContext();

    const record: SubresourceRequestRecord = {
      req_id: this.requests.length + 1,
      method: sanitizeHttpMethod(options.method),
      route_template: routeTemplate,
      observed_live_doc_id: docContext.observedLiveDocId,
      previous_nav_doc_id: docContext.previousNavDocId,
      event_doc_attribution: docContext.eventDocAttribution,
      transition_new_doc_id: docContext.transitionNewDocId,
      started_phase: options.phase,
      started_observed_seq: this.nextObservedSeq(),
      started_observed_mono_ms: this.nowMonoMs(),
      headers_observed_seq: null,
      headers_observed_mono_ms: null,
      ended_observed_seq: null,
      ended_observed_mono_ms: null,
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
    rec.headers_observed_seq = this.nextObservedSeq();
    rec.headers_observed_mono_ms = this.nowMonoMs();
    rec.http_status = options.status;
    // Receiving HTTP headers does NOT prove the response body finished downloading.
    if (rec.outcome === 'in_flight') {
      rec.outcome = 'headers_received_body_in_flight';
    }
    // Only true HTTP redirect statuses (301/302/303/307/308) record redirect hops; 304 is NOT a redirect.
    if (isHttpRedirectStatus(options.status)) {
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
    rec.ended_observed_seq = this.nextObservedSeq();
    rec.ended_observed_mono_ms = this.nowMonoMs();
    if (rec.outcome === 'failed') return;
    if (rec.http_status !== null && isHttpRedirectStatus(rec.http_status)) {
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
    rec.ended_observed_seq = this.nextObservedSeq();
    rec.ended_observed_mono_ms = this.nowMonoMs();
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
  }): StoredPageErrorSnapshot {
    const seq = this.nextObservedSeq();
    const errorMonoMs = this.nowMonoMs();
    const docContext = this.resolveCurrentDocContext();
    const candidates: PageErrorCandidateSnapshot[] = [];
    const countsBySource: Record<CandidateSource, number> = {
      current_live_doc: 0,
      previous_doc_possible_late: 0,
      new_doc: 0,
      unattributed: 0,
    };

    for (const rec of this.requests) {
      const source = this.classifyCandidateSource(rec, docContext);
      if (source === null) continue;

      const isInFlight = rec.ended_observed_mono_ms === null;
      let elapsedSinceEndMs: number | null = null;
      if (!isInFlight && rec.ended_observed_mono_ms !== null) {
        elapsedSinceEndMs = errorMonoMs - rec.ended_observed_mono_ms;
        if (elapsedSinceEndMs < 0 || elapsedSinceEndMs > PAGE_ERROR_CANDIDATE_WINDOW_MS) {
          continue;
        }
      }

      countsBySource[source] += 1;
      candidates.push({
        candidate_source: source,
        req_id: rec.req_id,
        method: rec.method,
        route_template: rec.route_template,
        observed_live_doc_id: rec.observed_live_doc_id,
        event_doc_attribution: rec.event_doc_attribution,
        started_phase: rec.started_phase,
        started_observed_seq: rec.started_observed_seq,
        started_observed_mono_ms: rec.started_observed_mono_ms,
        headers_observed_seq: rec.headers_observed_seq,
        headers_observed_mono_ms: rec.headers_observed_mono_ms,
        ended_observed_seq: rec.ended_observed_seq,
        ended_observed_mono_ms: rec.ended_observed_mono_ms,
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

    const snapshot: StoredPageErrorSnapshot = {
      page_error_index: this.pageErrorSnapshots.length + 1,
      observed_arrival_seq: seq,
      observed_mono_ms: errorMonoMs,
      phase: options.phase,
      observed_live_doc_id: docContext.observedLiveDocId,
      previous_nav_doc_id: docContext.previousNavDocId,
      event_doc_attribution: docContext.eventDocAttribution,
      transition_new_doc_id: docContext.transitionNewDocId,
      page_route_template: sanitizeRouteTemplate(options.rawPageUrl),
      error_category: classifyPageErrorCategory(options.errorName, options.errorMessage),
      referenced_route_template: classifyReferencedRoute(options.errorMessage),
      has_stack: Boolean(options.errorStack && options.errorStack.includes('    at ')),
      candidate_window_ms: PAGE_ERROR_CANDIDATE_WINDOW_MS,
      causation_claimed: false,
      candidate_count: candidates.length,
      candidate_counts_by_source: countsBySource,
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

    let pagehideVsNextCommit:
      | 'pagehide_arrived_before_next_commit'
      | 'pagehide_arrived_after_next_commit'
      | 'unknown' = 'unknown';
    if (oldDocPagehide !== 'unknown' && nextMainCommit !== 'unknown') {
      pagehideVsNextCommit =
        oldDocPagehide.observed_arrival_seq < nextMainCommit.observed_arrival_seq
          ? 'pagehide_arrived_before_next_commit'
          : 'pagehide_arrived_after_next_commit';
    }

    const compareObservedArrival = (
      a: number,
      target: { observed_arrival_seq: number } | 'unknown',
    ): ObservedArrivalRelation => {
      if (target === 'unknown') return 'unknown';
      return a < target.observed_arrival_seq ? 'arrived_before' : 'arrived_after';
    };

    const logoutDocRequests = this.requests
      .filter((rec) => {
        if (oldDocId !== 'unknown' && rec.observed_live_doc_id === oldDocId) {
          return true;
        }
        if (rec.observed_live_doc_id === 'unknown') {
          if (rec.started_phase === 'logout') return true;
          if (
            this.logoutStartedObservedSeq !== 'unknown'
            && (rec.ended_observed_seq === null || rec.ended_observed_seq >= this.logoutStartedObservedSeq)
          ) {
            return true;
          }
        }
        return false;
      })
      .map((rec) => ({
        ...rec,
        redirect_hops: rec.redirect_hops.map((hop) => ({ ...hop })),
        started_before_logout:
          this.logoutStartedObservedSeq === 'unknown'
            ? ('unknown' as const)
            : rec.started_observed_seq < this.logoutStartedObservedSeq,
      }));

    return {
      ordering_basis: 'node_observed_arrival_order_not_browser_causality',
      logout_started_observed_seq: this.logoutStartedObservedSeq,
      logout_started_observed_mono_ms: this.logoutStartedObservedMonoMs,
      logout_old_doc_id: oldDocId,
      old_doc_pagehide: oldDocPagehide === 'unknown' ? 'unknown' : { ...oldDocPagehide },
      next_main_document_commit: nextMainCommit === 'unknown' ? 'unknown' : { ...nextMainCommit },
      observed_arrival_old_doc_pagehide_vs_next_commit: pagehideVsNextCommit,
      main_document_commits: this.commits.map((c) => ({ ...c })),
      main_document_pagehides: this.pagehides.map((p) => ({ ...p })),
      logout_doc_subresource_requests: logoutDocRequests,
      page_error_snapshots: this.pageErrorSnapshots.map((snap) => ({
        ...snap,
        candidate_counts_by_source: { ...snap.candidate_counts_by_source },
        candidates: snap.candidates.map((c) => ({
          ...c,
          redirect_hops: c.redirect_hops.map((hop) => ({ ...hop })),
        })),
        observed_arrival_vs_old_doc_pagehide: compareObservedArrival(snap.observed_arrival_seq, oldDocPagehide),
        observed_arrival_vs_next_main_document_commit: compareObservedArrival(
          snap.observed_arrival_seq,
          nextMainCommit,
        ),
      })),
    };
  }
}
