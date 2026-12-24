import assert from 'node:assert/strict';

import {
  classifyReferencedRoute,
  evaluatePostLogoutBrowserWsOutcome,
  isHttpRedirectStatus,
  LogoutSubresourceDiagnostics,
  sanitizeNetError,
  sanitizePathnameTemplate,
} from './logoutDiagnostics.ts';

const INSTANCE_ORIGIN = 'https://localhost:5443';
const IDP_ORIGIN = 'http://127.0.0.1:18080';

export function check500vs501BoundaryAndFreeze(): void {
  let clockMs = 0;
  const diag = new LogoutSubresourceDiagnostics({
    instanceOrigin: INSTANCE_ORIGIN,
    idpOrigin: IDP_ORIGIN,
    nowMonoMs: () => clockMs,
  });

  diag.recordMainDocumentCommit({
    docKey: 'doc-key-chat-1',
    pathname: '/chat/ses_alpha',
    origin: INSTANCE_ORIGIN,
    phase: 'reload',
  });

  const reqAt501 = { id: '501ms' };
  const reqAt500 = { id: '500ms' };
  const reqAt0 = { id: '0ms' };
  const reqInFlight = { id: 'in-flight' };

  clockMs = 900;
  diag.recordRequestStart({
    requestKey: reqAt501,
    method: 'GET',
    rawUrl: `${INSTANCE_ORIGIN}/api/sessions/ses_alpha/messages`,
    phase: 'turn_3_neg',
  });
  clockMs = 999;
  diag.recordResponseHeaders({ requestKey: reqAt501, status: 200, rawUrl: `${INSTANCE_ORIGIN}/api/sessions/ses_alpha/messages` });
  diag.recordRequestFinished(reqAt501);

  clockMs = 950;
  diag.recordRequestStart({
    requestKey: reqAt500,
    method: 'GET',
    rawUrl: `${INSTANCE_ORIGIN}/api/sessions/ses_alpha/turn-state`,
    phase: 'turn_3_neg',
  });
  clockMs = 1000;
  diag.recordResponseHeaders({ requestKey: reqAt500, status: 200, rawUrl: `${INSTANCE_ORIGIN}/api/sessions/ses_alpha/turn-state` });
  diag.recordRequestFinished(reqAt500);

  clockMs = 1100;
  diag.recordRequestStart({
    requestKey: reqInFlight,
    method: 'GET',
    rawUrl: `${INSTANCE_ORIGIN}/api/sessions/ses_alpha/bootstrap`,
    phase: 'turn_3_neg',
  });

  clockMs = 1400;
  diag.markLogoutStarted('doc-key-chat-1');
  diag.recordRequestStart({
    requestKey: reqAt0,
    method: 'POST',
    rawUrl: `${INSTANCE_ORIGIN}/api/sessions/ses_alpha/mark-read`,
    phase: 'logout',
  });
  clockMs = 1500;
  diag.recordResponseHeaders({ requestKey: reqAt0, status: 200, rawUrl: `${INSTANCE_ORIGIN}/api/sessions/ses_alpha/mark-read` });
  diag.recordRequestFinished(reqAt0);

  // Page error at t=1500ms on single-document doc 1: 500ms (ended at 1000), 0ms (ended at 1500),
  // and in-flight are included; 501ms (ended at 999) is strictly excluded.
  const errSnap = diag.recordPageError({
    phase: 'logout',
    rawPageUrl: `${INSTANCE_ORIGIN}/chat/ses_alpha`,
    errorName: 'TypeError',
    errorMessage: `Fetch API cannot load ${INSTANCE_ORIGIN}/api/sessions/ses_alpha/bootstrap due to access control checks.`,
  });

  // Mutating reqInFlight AFTER pageerror must NOT alter the frozen point-in-time snapshot.
  clockMs = 1550;
  diag.recordRequestFailed(reqInFlight, 'net::ERR_ABORTED');

  assert.equal(errSnap.event_doc_attribution, 'single_document_only');
  assert.equal(errSnap.observed_live_doc_id, 1);
  assert.equal(errSnap.previous_nav_doc_id, 'unknown');
  assert.equal(errSnap.causation_claimed, false);
  assert.equal(errSnap.candidate_count, 3);
  assert.deepEqual(errSnap.candidate_counts_by_source, {
    current_live_doc: 3,
    previous_doc_possible_late: 0,
    new_doc: 0,
    unattributed: 0,
  });
  assert.deepEqual(
    errSnap.candidates.map((c) => ({
      source: c.candidate_source,
      route: c.route_template,
      state: c.state_at_pageerror,
      elapsed: c.elapsed_since_end_ms,
    })),
    [
      { source: 'current_live_doc', route: '/api/sessions/:id/turn-state', state: 'completed', elapsed: 500 },
      { source: 'current_live_doc', route: '/api/sessions/:id/bootstrap', state: 'in_flight', elapsed: null },
      { source: 'current_live_doc', route: '/api/sessions/:id/mark-read', state: 'completed', elapsed: 0 },
    ],
  );

  const summary = diag.buildSnapshot();
  assert.equal(/proven/i.test(JSON.stringify(summary)), false);
  assert.equal(summary.ordering_basis, 'node_observed_arrival_order_not_browser_causality');
  assert.equal(summary.logout_doc_subresource_requests.length, 4);
  const bootstrapRec = summary.logout_doc_subresource_requests.find((r) => r.route_template === '/api/sessions/:id/bootstrap');
  assert.equal(bootstrapRec?.started_before_logout, true);
  assert.equal(bootstrapRec?.outcome, 'failed');
  assert.equal(bootstrapRec?.failure_category, 'aborted_or_cancelled');
}

export function checkOutOfOrderNewCommitBeforeOldPageErrorAndFailed(): void {
  let clockMs = 100;
  const diag = new LogoutSubresourceDiagnostics({
    instanceOrigin: INSTANCE_ORIGIN,
    idpOrigin: IDP_ORIGIN,
    nowMonoMs: () => clockMs,
  });

  // Doc 1 (earlier unrelated document, must NOT leak into doc 2 -> doc 3 transition).
  diag.recordMainDocumentCommit({
    docKey: 'doc-1',
    pathname: '/chat/ses_1',
    origin: INSTANCE_ORIGIN,
    phase: 'turn_1',
  });
  const doc1Req = { id: 'doc1-req' };
  diag.recordRequestStart({
    requestKey: doc1Req,
    method: 'GET',
    rawUrl: `${INSTANCE_ORIGIN}/api/sessions/ses_1/activity`,
    phase: 'turn_1',
  });

  // Reload to Doc 2 and confirm live page is Doc 2 (previous_nav_doc_id = 1).
  clockMs = 200;
  diag.recordRequestStart({
    requestKey: { id: 'nav-reload' },
    method: 'GET',
    rawUrl: `${INSTANCE_ORIGIN}/chat/ses_1`,
    phase: 'reload',
    isNavigationRequest: true,
  });
  diag.recordMainDocumentCommit({
    docKey: 'doc-2',
    pathname: '/chat/ses_1',
    origin: INSTANCE_ORIGIN,
    phase: 'reload',
  });
  assert.equal(diag.confirmActiveMainDocument('doc-2'), 2);

  // Doc 2 starts a session subresource request before logout navigation begins.
  clockMs = 500;
  const oldDocBootstrap = { id: 'old-doc-bootstrap' };
  const oldRec = diag.recordRequestStart({
    requestKey: oldDocBootstrap,
    method: 'GET',
    rawUrl: `${INSTANCE_ORIGIN}/api/sessions/ses_1/bootstrap`,
    phase: 'turn_3_neg',
  });
  assert.equal(oldRec?.observed_live_doc_id, 2);
  assert.equal(oldRec?.previous_nav_doc_id, 1);
  assert.equal(oldRec?.event_doc_attribution, 'observed_live_doc_only');

  // Logout starts -> main-frame navigation to /auth/login begins -> transition active (previous=2, new=unknown).
  clockMs = 600;
  diag.markLogoutStarted('doc-2');
  diag.recordRequestStart({
    requestKey: { id: 'nav-logout' },
    method: 'GET',
    rawUrl: `${INSTANCE_ORIGIN}/auth/login`,
    phase: 'logout',
    isNavigationRequest: true,
  });

  // Unattributed request arrives during transition.
  clockMs = 610;
  const transitionReq = { id: 'transition-req' };
  const transRec = diag.recordRequestStart({
    requestKey: transitionReq,
    method: 'GET',
    rawUrl: `${INSTANCE_ORIGIN}/api/sessions/ses_1/turn-state`,
    phase: 'logout',
  });
  assert.equal(transRec?.observed_live_doc_id, 'unknown');
  assert.equal(transRec?.previous_nav_doc_id, 2);
  assert.equal(transRec?.event_doc_attribution, 'ambiguous_document');

  // OUT-OF-ORDER RACE 1: New doc 3 commit RPC arrives at Node FIRST, BEFORE old doc 2's failed & pageerror!
  clockMs = 620;
  diag.recordMainDocumentCommit({
    docKey: 'doc-3',
    pathname: '/oauth/authorize',
    origin: IDP_ORIGIN,
    phase: 'logout',
  });

  // Old doc 2's requestfailed arrives AFTER doc 3's commit RPC -> must keep observed_live_doc_id = 2!
  clockMs = 625;
  diag.recordRequestFailed(oldDocBootstrap, 'net::ERR_ABORTED');

  // Old doc 2's pageerror arrives AFTER doc 3's commit RPC -> must NOT be falsely attributed to doc 3!
  clockMs = 630;
  const errSnap = diag.recordPageError({
    phase: 'logout',
    rawPageUrl: `${INSTANCE_ORIGIN}/chat/ses_1`,
    errorName: 'TypeError',
    errorMessage: `Fetch API cannot load ${INSTANCE_ORIGIN}/api/sessions/ses_1/bootstrap due to access control checks.`,
  });

  assert.equal(errSnap.event_doc_attribution, 'ambiguous_document');
  assert.equal(errSnap.observed_live_doc_id, 'unknown');
  assert.equal(errSnap.previous_nav_doc_id, 2);
  assert.equal(errSnap.transition_new_doc_id, 3);
  assert.equal(errSnap.causation_claimed, false);
  // Must include previous_doc_possible_late (doc 2's failed bootstrap) AND unattributed (transition turn-state),
  // and must EXCLUDE unrelated earlier doc 1's request.
  assert.equal(errSnap.candidate_count, 2);
  assert.deepEqual(errSnap.candidate_counts_by_source, {
    current_live_doc: 0,
    previous_doc_possible_late: 1,
    new_doc: 0,
    unattributed: 1,
  });
  const prevCand = errSnap.candidates.find((c) => c.candidate_source === 'previous_doc_possible_late');
  const unattrCand = errSnap.candidates.find((c) => c.candidate_source === 'unattributed');
  assert.equal(prevCand?.route_template, '/api/sessions/:id/bootstrap');
  assert.equal(prevCand?.observed_live_doc_id, 2);
  assert.equal(prevCand?.state_at_pageerror, 'failed');
  assert.equal(prevCand?.failure_category, 'aborted_or_cancelled');
  assert.equal(prevCand?.elapsed_since_end_ms, 5);
  assert.equal(unattrCand?.route_template, '/api/sessions/:id/turn-state');
  assert.equal(unattrCand?.observed_live_doc_id, 'unknown');
  assert.equal(unattrCand?.state_at_pageerror, 'in_flight');

  const summary = diag.buildSnapshot();
  assert.equal(/proven/i.test(JSON.stringify(summary)), false);
  assert.equal(summary.page_error_snapshots[0]?.observed_arrival_vs_next_main_document_commit, 'arrived_after');
  assert.equal(summary.page_error_snapshots[0]?.observed_arrival_vs_old_doc_pagehide, 'unknown');
}

export function checkOutOfOrderNewDocRequestBeforeCommitRpc(): void {
  let clockMs = 100;
  const diag = new LogoutSubresourceDiagnostics({
    instanceOrigin: INSTANCE_ORIGIN,
    idpOrigin: IDP_ORIGIN,
    nowMonoMs: () => clockMs,
  });

  diag.recordMainDocumentCommit({
    docKey: 'doc-1',
    pathname: '/chat/ses_1',
    origin: INSTANCE_ORIGIN,
    phase: 'turn_2',
  });

  // Main-frame reload navigation starts -> immediately opens ambiguous_document window.
  clockMs = 200;
  diag.recordRequestStart({
    requestKey: { id: 'nav-2' },
    method: 'GET',
    rawUrl: `${INSTANCE_ORIGIN}/chat/ses_1`,
    phase: 'reload',
    isNavigationRequest: true,
  });

  // Negative control: cannot confirm pre-nav doc-1 once navigation away from it started.
  assert.equal(diag.confirmActiveMainDocument('doc-1'), 'unknown');

  // OUT-OF-ORDER RACE 2: New doc 2 fires GET /messages and Playwright delivers it BEFORE doc 2 commit RPC!
  clockMs = 220;
  const earlyNewDocReq = { id: 'early-new-doc-req' };
  const earlyRec = diag.recordRequestStart({
    requestKey: earlyNewDocReq,
    method: 'GET',
    rawUrl: `${INSTANCE_ORIGIN}/api/sessions/ses_1/messages`,
    phase: 'reload',
  });
  // Must NOT be falsely attributed to old doc 1!
  assert.equal(earlyRec?.observed_live_doc_id, 'unknown');
  assert.equal(earlyRec?.event_doc_attribution, 'ambiguous_document');
  assert.equal(earlyRec?.previous_nav_doc_id, 1);
  assert.equal(earlyRec?.transition_new_doc_id, 'unknown');

  // Doc 2 commit RPC arrives AFTER the early request.
  clockMs = 230;
  diag.recordMainDocumentCommit({
    docKey: 'doc-2',
    pathname: '/chat/ses_1',
    origin: INSTANCE_ORIGIN,
    phase: 'reload',
  });

  // Negative control: confirming with unknown or wrong docKey must NOT clear ambiguous_document.
  assert.equal(diag.confirmActiveMainDocument('wrong-key'), 'unknown');
  assert.equal(diag.confirmActiveMainDocument('doc-1'), 'unknown');
  assert.equal(diag.confirmActiveMainDocument(null), 'unknown');

  // Pageerror during transition sees the early request labeled 'unattributed', not 'previous_doc_possible_late'.
  clockMs = 240;
  const errDuringTransition = diag.recordPageError({
    phase: 'reload',
    rawPageUrl: `${INSTANCE_ORIGIN}/chat/ses_1`,
    errorName: 'TypeError',
    errorMessage: 'Load failed',
  });
  assert.equal(errDuringTransition.event_doc_attribution, 'ambiguous_document');
  assert.equal(errDuringTransition.candidate_count, 1);
  assert.equal(errDuringTransition.candidates[0]?.candidate_source, 'unattributed');
  assert.equal(errDuringTransition.candidates[0]?.observed_live_doc_id, 'unknown');

  // Even after confirming doc-2 as live page, event attribution stays observed_live_doc_only (never proven),
  // previous_nav_doc_id stays 1, and the still-in-flight early request remains honestly unattributed.
  assert.equal(diag.confirmActiveMainDocument('doc-2'), 2);
  clockMs = 250;
  const errAfterConfirm = diag.recordPageError({
    phase: 'reload',
    rawPageUrl: `${INSTANCE_ORIGIN}/chat/ses_1`,
    errorName: 'TypeError',
    errorMessage: 'Load failed',
  });
  assert.equal(errAfterConfirm.event_doc_attribution, 'observed_live_doc_only');
  assert.equal(errAfterConfirm.observed_live_doc_id, 2);
  assert.equal(errAfterConfirm.previous_nav_doc_id, 1);
  assert.equal(errAfterConfirm.causation_claimed, false);
  assert.equal(errAfterConfirm.candidates[0]?.candidate_source, 'unattributed');
}

export function checkPreviousDocLateCandidatesAfterConfirmation(): void {
  // Single-variable old-red/new-green contract:
  // Confirming liveDocKey only identifies the live page (`observed_live_doc_id`); it NEVER proves
  // that a subsequent Playwright pageerror came from it. Previous-nav-doc requests still in-flight
  // or ended within [0, 500]ms MUST remain included as `previous_doc_possible_late`, while 501ms
  // and unrelated earlier documents (< previous_nav_doc_id) MUST stay excluded.
  let clockMs = 100;
  const diag = new LogoutSubresourceDiagnostics({
    instanceOrigin: INSTANCE_ORIGIN,
    idpOrigin: IDP_ORIGIN,
    nowMonoMs: () => clockMs,
  });

  // Doc 1 commits and starts three requests: one in-flight, one ended at t=500 (500ms before err),
  // and one ended at t=499 (501ms before err).
  diag.recordMainDocumentCommit({
    docKey: 'doc-1',
    pathname: '/chat/ses_1',
    origin: INSTANCE_ORIGIN,
    phase: 'turn_2',
  });
  const doc1InFlight = { id: 'doc1-inflight' };
  const doc1Ended500 = { id: 'doc1-ended-500' };
  const doc1Ended501 = { id: 'doc1-ended-501' };

  diag.recordRequestStart({
    requestKey: doc1InFlight,
    method: 'GET',
    rawUrl: `${INSTANCE_ORIGIN}/api/sessions/ses_1/activity`,
    phase: 'turn_2',
  });
  diag.recordRequestStart({
    requestKey: doc1Ended500,
    method: 'GET',
    rawUrl: `${INSTANCE_ORIGIN}/api/sessions/ses_1/queue`,
    phase: 'turn_2',
  });
  diag.recordRequestStart({
    requestKey: doc1Ended501,
    method: 'GET',
    rawUrl: `${INSTANCE_ORIGIN}/api/sessions/ses_1/draft`,
    phase: 'turn_2',
  });

  clockMs = 499;
  diag.recordResponseHeaders({ requestKey: doc1Ended501, status: 200, rawUrl: `${INSTANCE_ORIGIN}/api/sessions/ses_1/draft` });
  diag.recordRequestFinished(doc1Ended501);

  clockMs = 500;
  diag.recordResponseHeaders({ requestKey: doc1Ended500, status: 200, rawUrl: `${INSTANCE_ORIGIN}/api/sessions/ses_1/queue` });
  diag.recordRequestFinished(doc1Ended500);

  // Real reload -> Doc 2 confirmed active.
  clockMs = 600;
  diag.recordMainDocumentCommit({
    docKey: 'doc-2',
    pathname: '/chat/ses_1',
    origin: INSTANCE_ORIGIN,
    phase: 'reload',
  });
  assert.equal(diag.confirmActiveMainDocument('doc-2'), 2);

  // Pageerror at t=1000ms on confirmed Doc 2:
  // - doc1InFlight (still in-flight) -> included as previous_doc_possible_late
  // - doc1Ended500 (ended at 500ms => elapsed 500ms) -> included as previous_doc_possible_late
  // - doc1Ended501 (ended at 499ms => elapsed 501ms) -> excluded
  clockMs = 1000;
  const afterConfirmSnap = diag.recordPageError({
    phase: 'reload',
    rawPageUrl: `${INSTANCE_ORIGIN}/chat/ses_1`,
    errorName: 'TypeError',
    errorMessage: `Fetch API cannot load ${INSTANCE_ORIGIN}/api/sessions/ses_1/activity due to access control checks.`,
  });
  assert.equal(afterConfirmSnap.event_doc_attribution, 'observed_live_doc_only');
  assert.equal(afterConfirmSnap.observed_live_doc_id, 2);
  assert.equal(afterConfirmSnap.previous_nav_doc_id, 1);
  assert.equal(afterConfirmSnap.causation_claimed, false);
  assert.equal(afterConfirmSnap.candidate_count, 2);
  assert.deepEqual(afterConfirmSnap.candidate_counts_by_source, {
    current_live_doc: 0,
    previous_doc_possible_late: 2,
    new_doc: 0,
    unattributed: 0,
  });
  assert.deepEqual(
    afterConfirmSnap.candidates.map((c) => ({
      source: c.candidate_source,
      route: c.route_template,
      liveDoc: c.observed_live_doc_id,
      state: c.state_at_pageerror,
      elapsed: c.elapsed_since_end_ms,
    })),
    [
      {
        source: 'previous_doc_possible_late',
        route: '/api/sessions/:id/activity',
        liveDoc: 1,
        state: 'in_flight',
        elapsed: null,
      },
      {
        source: 'previous_doc_possible_late',
        route: '/api/sessions/:id/queue',
        liveDoc: 1,
        state: 'completed',
        elapsed: 500,
      },
    ],
  );

  // Now test 3-document chain (doc 1 -> doc 2 -> doc 3) to verify unrelated earlier doc 1 does NOT mix in.
  clockMs = 1100;
  const doc2InFlight = { id: 'doc2-inflight' };
  const doc2Ended500 = { id: 'doc2-ended-500' };
  const doc2Ended501 = { id: 'doc2-ended-501' };
  diag.recordRequestStart({
    requestKey: doc2InFlight,
    method: 'GET',
    rawUrl: `${INSTANCE_ORIGIN}/api/sessions/ses_1/bootstrap`,
    phase: 'turn_3_neg',
  });
  diag.recordRequestStart({
    requestKey: doc2Ended500,
    method: 'GET',
    rawUrl: `${INSTANCE_ORIGIN}/api/sessions/ses_1/turn-state`,
    phase: 'turn_3_neg',
  });
  diag.recordRequestStart({
    requestKey: doc2Ended501,
    method: 'GET',
    rawUrl: `${INSTANCE_ORIGIN}/api/sessions/ses_1/mark-read`,
    phase: 'turn_3_neg',
  });
  clockMs = 1499;
  diag.recordResponseHeaders({ requestKey: doc2Ended501, status: 200, rawUrl: `${INSTANCE_ORIGIN}/api/sessions/ses_1/mark-read` });
  diag.recordRequestFinished(doc2Ended501);
  clockMs = 1500;
  diag.recordResponseHeaders({ requestKey: doc2Ended500, status: 200, rawUrl: `${INSTANCE_ORIGIN}/api/sessions/ses_1/turn-state` });
  diag.recordRequestFinished(doc2Ended500);

  // Navigate doc 2 -> doc 3 and confirm doc 3 as live page (previous_nav_doc_id = 2).
  clockMs = 1600;
  diag.recordMainDocumentCommit({
    docKey: 'doc-3',
    pathname: '/chat/ses_1',
    origin: INSTANCE_ORIGIN,
    phase: 'reload',
  });
  assert.equal(diag.confirmActiveMainDocument('doc-3'), 3);

  // Late pagehide from doc 2 arriving AFTER doc 3 was confirmed must NOT clobber doc 3's live state.
  clockMs = 1610;
  diag.recordMainDocumentPagehide({
    docKey: 'doc-2',
    pathname: '/chat/ses_1',
    origin: INSTANCE_ORIGIN,
    persisted: false,
    phase: 'reload',
  });

  // Doc 3 starts its own request.
  clockMs = 1700;
  const doc3InFlight = { id: 'doc3-inflight' };
  diag.recordRequestStart({
    requestKey: doc3InFlight,
    method: 'GET',
    rawUrl: `${INSTANCE_ORIGIN}/api/sessions/ses_1/messages`,
    phase: 'logout',
  });

  // Even though doc1InFlight is STILL in-flight, doc 1 is an earlier document (< previous_nav_doc_id=2)
  // and MUST NOT mix into doc 3's pageerror candidates.
  clockMs = 2000;
  const doc3Snap = diag.recordPageError({
    phase: 'logout',
    rawPageUrl: `${INSTANCE_ORIGIN}/chat/ses_1`,
    errorName: 'TypeError',
    errorMessage: 'Load failed',
  });
  assert.equal(doc3Snap.event_doc_attribution, 'observed_live_doc_only');
  assert.equal(doc3Snap.observed_live_doc_id, 3);
  assert.equal(doc3Snap.previous_nav_doc_id, 2);
  assert.equal(doc3Snap.causation_claimed, false);
  assert.equal(doc3Snap.candidate_count, 3);
  assert.deepEqual(doc3Snap.candidate_counts_by_source, {
    current_live_doc: 1,
    previous_doc_possible_late: 2,
    new_doc: 0,
    unattributed: 0,
  });
  assert.deepEqual(
    doc3Snap.candidates.map((c) => ({
      source: c.candidate_source,
      route: c.route_template,
      liveDoc: c.observed_live_doc_id,
      elapsed: c.elapsed_since_end_ms,
    })),
    [
      { source: 'previous_doc_possible_late', route: '/api/sessions/:id/bootstrap', liveDoc: 2, elapsed: null },
      { source: 'previous_doc_possible_late', route: '/api/sessions/:id/turn-state', liveDoc: 2, elapsed: 500 },
      { source: 'current_live_doc', route: '/api/sessions/:id/messages', liveDoc: 3, elapsed: null },
    ],
  );
  assert.equal(/proven/i.test(JSON.stringify(diag.buildSnapshot())), false);

  // Clean zero-candidate negative control: when neither current live doc nor previous nav doc
  // has any in-flight or [0, 500]ms subresource request, candidate_count is 0.
  let cleanClock = 100;
  const cleanDiag = new LogoutSubresourceDiagnostics({
    instanceOrigin: INSTANCE_ORIGIN,
    idpOrigin: IDP_ORIGIN,
    nowMonoMs: () => cleanClock,
  });
  cleanDiag.recordMainDocumentCommit({
    docKey: 'clean-doc-1',
    pathname: '/chat/ses_clean',
    origin: INSTANCE_ORIGIN,
    phase: 'turn_2',
  });
  cleanClock = 200;
  cleanDiag.recordMainDocumentCommit({
    docKey: 'clean-doc-2',
    pathname: '/chat/ses_clean',
    origin: INSTANCE_ORIGIN,
    phase: 'reload',
  });
  assert.equal(cleanDiag.confirmActiveMainDocument('clean-doc-2'), 2);
  cleanClock = 300;
  const zeroSnap = cleanDiag.recordPageError({
    phase: 'reload',
    rawPageUrl: `${INSTANCE_ORIGIN}/chat/ses_clean`,
    errorName: 'TypeError',
    errorMessage: 'Load failed',
  });
  assert.equal(zeroSnap.event_doc_attribution, 'observed_live_doc_only');
  assert.equal(zeroSnap.observed_live_doc_id, 2);
  assert.equal(zeroSnap.previous_nav_doc_id, 1);
  assert.equal(zeroSnap.candidate_count, 0);
  assert.equal(zeroSnap.causation_claimed, false);
}

export function checkHeaders304AndRedirects(): void {
  let clockMs = 100;
  const diag = new LogoutSubresourceDiagnostics({
    instanceOrigin: INSTANCE_ORIGIN,
    idpOrigin: IDP_ORIGIN,
    nowMonoMs: () => clockMs,
  });

  diag.recordMainDocumentCommit({
    docKey: 'doc-1',
    pathname: '/chat/ses_1',
    origin: INSTANCE_ORIGIN,
    phase: 'turn_2',
  });
  clockMs = 200;
  diag.recordMainDocumentCommit({
    docKey: 'doc-2',
    pathname: '/chat/ses_1',
    origin: INSTANCE_ORIGIN,
    phase: 'reload',
  });
  assert.equal(diag.confirmActiveMainDocument('doc-2'), 2);

  // 304 Not Modified must NOT be treated as a redirect.
  assert.equal(isHttpRedirectStatus(304), false);
  for (const redirectCode of [301, 302, 303, 307, 308]) {
    assert.equal(isHttpRedirectStatus(redirectCode), true);
  }
  clockMs = 250;
  const req304 = { id: 'req-304' };
  diag.recordRequestStart({
    requestKey: req304,
    method: 'GET',
    rawUrl: `${INSTANCE_ORIGIN}/api/sessions/ses_1/draft`,
    phase: 'turn_3_neg',
  });
  clockMs = 260;
  diag.recordResponseHeaders({
    requestKey: req304,
    status: 304,
    rawUrl: `${INSTANCE_ORIGIN}/api/sessions/ses_1/draft`,
    rawLocationHeader: `${IDP_ORIGIN}/oauth/authorize`,
  });
  diag.recordRequestFinished(req304);

  // Headers received (200) does NOT mark body completed or ended; even 800ms after headers,
  // it remains headers_received_body_in_flight and appears as an in-flight candidate.
  clockMs = 300;
  const reqHeadersOnly = { id: 'headers-only' };
  diag.recordRequestStart({
    requestKey: reqHeadersOnly,
    method: 'GET',
    rawUrl: `${INSTANCE_ORIGIN}/api/sessions/ses_1/messages`,
    phase: 'turn_3_neg',
  });
  clockMs = 320;
  diag.recordResponseHeaders({
    requestKey: reqHeadersOnly,
    status: 200,
    rawUrl: `${INSTANCE_ORIGIN}/api/sessions/ses_1/messages`,
  });

  clockMs = 1120;
  const singleSnap = diag.recordPageError({
    phase: 'logout',
    rawPageUrl: `${INSTANCE_ORIGIN}/chat/ses_1`,
    errorName: 'TypeError',
    errorMessage: 'Load failed',
  });
  assert.equal(singleSnap.event_doc_attribution, 'observed_live_doc_only');
  assert.equal(singleSnap.candidate_count, 1);
  assert.equal(singleSnap.causation_claimed, false);
  assert.equal(singleSnap.candidates[0]?.candidate_source, 'current_live_doc');
  assert.equal(singleSnap.candidates[0]?.state_at_pageerror, 'headers_received_body_in_flight');
  assert.equal(singleSnap.candidates[0]?.body_completed, false);
  assert.equal(singleSnap.candidates[0]?.ended_observed_mono_ms, null);
  assert.equal(singleSnap.candidates[0]?.elapsed_since_end_ms, null);

  clockMs = 1200;
  diag.recordRequestFinished(reqHeadersOnly);

  // Redirect (302) to synthetic IdP origin records status + target origin class without raw Location URL.
  // Request failure is recorded as a fact about that request only; causation_claimed remains false.
  clockMs = 1900;
  diag.markLogoutStarted('doc-2');
  const reqRedirect = { id: 'redirect-root' };
  const reqRedirectChild = { id: 'redirect-child' };
  diag.recordRequestStart({
    requestKey: reqRedirect,
    method: 'GET',
    rawUrl: `${INSTANCE_ORIGIN}/api/sessions/ses_1/turn-state`,
    phase: 'logout',
  });
  clockMs = 1910;
  diag.recordResponseHeaders({
    requestKey: reqRedirect,
    status: 302,
    rawUrl: `${INSTANCE_ORIGIN}/api/sessions/ses_1/turn-state`,
    rawLocationHeader: `${IDP_ORIGIN}/oauth/authorize?state=secret_state&nonce=secret_nonce`,
  });
  diag.recordRequestFinished(reqRedirect);
  diag.recordRequestStart({
    requestKey: reqRedirectChild,
    method: 'GET',
    rawUrl: `${IDP_ORIGIN}/oauth/authorize?state=secret_state&nonce=secret_nonce`,
    phase: 'logout',
    redirectedFromKey: reqRedirect,
  });
  clockMs = 1920;
  diag.recordRequestFailed(reqRedirectChild, 'Fetch failed due to access control checks');

  const redirectErr = diag.recordPageError({
    phase: 'logout',
    rawPageUrl: `${INSTANCE_ORIGIN}/chat/ses_1`,
    errorName: 'TypeError',
    errorMessage: `Fetch API cannot load ${INSTANCE_ORIGIN}/api/sessions/ses_1/turn-state due to access control checks.`,
  });
  assert.equal(redirectErr.causation_claimed, false);
  assert.equal(redirectErr.candidate_count, 2);
  const rootCand = redirectErr.candidates.find((c) => c.redirect_from_req_id === null);
  const childCand = redirectErr.candidates.find((c) => c.redirect_from_req_id !== null);
  assert.equal(rootCand?.state_at_pageerror, 'redirected');
  assert.equal(rootCand?.http_status, 302);
  assert.equal(rootCand?.redirect_target_origin_class, 'synthetic_idp_origin');
  assert.deepEqual(rootCand?.redirect_hops, [{ hop_index: 1, http_status: 302, target_origin_class: 'synthetic_idp_origin' }]);
  assert.equal(childCand?.state_at_pageerror, 'failed');
  assert.equal(childCand?.failure_category, 'access_control_checks');
  assert.equal(childCand?.observed_live_doc_id, 2);

  // Confirm 304 record in logout_doc_subresource_requests was completed (not redirected).
  const snap = diag.buildSnapshot();
  assert.equal(/proven/i.test(JSON.stringify(snap)), false);
  const rec304 = snap.logout_doc_subresource_requests.find((r) => r.http_status === 304);
  assert.equal(rec304?.outcome, 'completed');
  assert.equal(rec304?.body_completed, true);
  assert.equal(rec304?.redirect_target_origin_class, null);
  assert.deepEqual(rec304?.redirect_hops, []);
}

export function checkPagehideCommitOrderUnknownAndSanitization(): void {
  let clockMs = 500;
  const diag = new LogoutSubresourceDiagnostics({
    instanceOrigin: INSTANCE_ORIGIN,
    idpOrigin: IDP_ORIGIN,
    nowMonoMs: () => clockMs,
  });

  const secretSessionId = 'ses_ultra_secret_999';
  const secretQueryToken = 'tok_secret_value_abc123';
  const secretCookie = '__Host-vibe_remote_session=cookie_secret_xyz';
  const secretDocKey = 'internal_doc_key_do_not_serialize_777';
  const secretErrText = `Bearer eyJ_secret_jwt ${secretCookie} ${INSTANCE_ORIGIN}/api/sessions/${secretSessionId}/draft?token=${secretQueryToken}`;

  // Before any commit, pageerror reports unknown attribution.
  const preCommitErr = diag.recordPageError({
    phase: 'login',
    rawPageUrl: `${INSTANCE_ORIGIN}/`,
    errorName: 'TypeError',
    errorMessage: secretErrText,
  });
  assert.equal(preCommitErr.event_doc_attribution, 'unknown');
  assert.equal(preCommitErr.observed_live_doc_id, 'unknown');
  assert.equal(preCommitErr.candidate_count, 0);

  // Commit old document (doc 1), mark logout, fire pageerror, then pagehide, then next real commit (doc 2).
  clockMs = 600;
  diag.recordMainDocumentCommit({
    docKey: secretDocKey,
    pathname: `/chat/${secretSessionId}`,
    origin: INSTANCE_ORIGIN,
    phase: 'reload',
  });
  clockMs = 700;
  diag.markLogoutStarted(secretDocKey);
  const reqSecret = { id: 'secret-req' };
  diag.recordRequestStart({
    requestKey: reqSecret,
    method: 'PATCH',
    rawUrl: `${INSTANCE_ORIGIN}/api/sessions/${secretSessionId}/draft?token=${secretQueryToken}`,
    phase: 'logout',
  });
  clockMs = 710;
  diag.recordPageError({
    phase: 'logout',
    rawPageUrl: `${INSTANCE_ORIGIN}/chat/${secretSessionId}?token=${secretQueryToken}`,
    errorName: 'TypeError',
    errorMessage: secretErrText,
    errorStack: `TypeError: ${secretErrText}\n    at https://localhost:5443/assets/index.js:1:2`,
  });
  clockMs = 750;
  diag.recordMainDocumentPagehide({
    docKey: secretDocKey,
    pathname: `/chat/${secretSessionId}`,
    origin: INSTANCE_ORIGIN,
    persisted: false,
    phase: 'logout',
  });
  // Negative control: confirming a document that already emitted pagehide must fail ('unknown').
  assert.equal(diag.confirmActiveMainDocument(secretDocKey), 'unknown');

  clockMs = 780;
  diag.recordMainDocumentCommit({
    docKey: 'next_doc_key_888',
    pathname: '/oauth/authorize',
    origin: IDP_ORIGIN,
    phase: 'logout',
  });

  const snap = diag.buildSnapshot();
  assert.equal(snap.ordering_basis, 'node_observed_arrival_order_not_browser_causality');
  assert.equal(snap.logout_old_doc_id, 1);
  assert.notEqual(snap.old_doc_pagehide, 'unknown');
  assert.notEqual(snap.next_main_document_commit, 'unknown');
  assert.equal(snap.observed_arrival_old_doc_pagehide_vs_next_commit, 'pagehide_arrived_before_next_commit');
  if (snap.old_doc_pagehide !== 'unknown' && snap.next_main_document_commit !== 'unknown') {
    assert.equal(snap.old_doc_pagehide.doc_id, 1);
    assert.equal(snap.next_main_document_commit.doc_id, 2);
    assert.equal(snap.next_main_document_commit.origin_class, 'synthetic_idp_origin');
  }
  const logoutErr = snap.page_error_snapshots[1];
  assert.equal(logoutErr?.observed_arrival_vs_old_doc_pagehide, 'arrived_before');
  assert.equal(logoutErr?.observed_arrival_vs_next_main_document_commit, 'arrived_before');
  assert.equal(logoutErr?.referenced_route_template, '/api/sessions/:id/draft');
  assert.equal(logoutErr?.has_stack, true);

  // Missing pagehide / missing next commit serialize explicitly as 'unknown'.
  const missingDiag = new LogoutSubresourceDiagnostics({
    instanceOrigin: INSTANCE_ORIGIN,
    idpOrigin: IDP_ORIGIN,
    nowMonoMs: () => 10,
  });
  missingDiag.recordMainDocumentCommit({
    docKey: 'only-doc',
    pathname: '/chat/ses_2',
    origin: INSTANCE_ORIGIN,
    phase: 'reload',
  });
  missingDiag.markLogoutStarted('only-doc');
  const missingSnap = missingDiag.buildSnapshot();
  assert.equal(missingSnap.old_doc_pagehide, 'unknown');
  assert.equal(missingSnap.next_main_document_commit, 'unknown');
  assert.equal(missingSnap.observed_arrival_old_doc_pagehide_vs_next_commit, 'unknown');

  // Strict sanitization: ZERO raw session IDs, query tokens, cookies, raw URLs, raw error text,
  // internal keys, or 'proven' strings anywhere in serialized output.
  const serialized = JSON.stringify(snap);
  assert.equal(/proven/i.test(serialized), false, 'serialized diagnostics must never emit proven');
  for (const forbidden of [
    secretSessionId,
    secretQueryToken,
    secretCookie,
    secretDocKey,
    'next_doc_key_888',
    'eyJ_secret_jwt',
    'https://localhost:5443',
    'http://127.0.0.1:18080',
    '/assets/index.js',
  ]) {
    assert.equal(serialized.includes(forbidden), false, `serialized diagnostics leaked forbidden token: ${forbidden}`);
  }

  assert.equal(sanitizePathnameTemplate(`/api/sessions/${secretSessionId}/turn-state`), '/api/sessions/:id/turn-state');
  assert.equal(sanitizePathnameTemplate(`/api/sessions/${secretSessionId}/unlisted-leaf`), '/api/sessions/:id/other-subresource');
  assert.equal(
    classifyReferencedRoute(`Fetch API cannot load ${INSTANCE_ORIGIN}/api/sessions/${secretSessionId}/turn-state?x=1 due to access control checks.`),
    '/api/sessions/:id/turn-state',
  );
}

export function checkPostLogoutBrowserWsOutcomeAndNetError(): void {
  // Red case: a socket still open while the page remains on our own origin must fail.
  assert.equal(
    evaluatePostLogoutBrowserWsOutcome({
      sockets: [{ closed: false }],
      pageUrl: `${INSTANCE_ORIGIN}/chat/ses_1`,
      idpOrigin: IDP_ORIGIN,
    }),
    'failed',
  );
  // Opaque/error document or unparseable URL with an open socket must also fail.
  assert.equal(
    evaluatePostLogoutBrowserWsOutcome({
      sockets: [{ closed: false }],
      pageUrl: 'chrome-error://chromewebdata/',
      idpOrigin: IDP_ORIGIN,
    }),
    'failed',
  );
  assert.equal(
    evaluatePostLogoutBrowserWsOutcome({
      sockets: [{ closed: false }],
      pageUrl: 'not-a-url',
      idpOrigin: IDP_ORIGIN,
    }),
    'failed',
  );
  // Cross-origin IdP document committed before CDP delivered webSocketClosed.
  assert.equal(
    evaluatePostLogoutBrowserWsOutcome({
      sockets: [{ closed: false }],
      pageUrl: `${IDP_ORIGIN}/oauth/authorize?state=abc`,
      idpOrigin: IDP_ORIGIN,
    }),
    'passed_document_replaced',
  );
  // Every socket seen closed stays 'passed' even if already on IdP origin.
  assert.equal(
    evaluatePostLogoutBrowserWsOutcome({
      sockets: [{ closed: true }],
      pageUrl: `${IDP_ORIGIN}/oauth/authorize`,
      idpOrigin: IDP_ORIGIN,
    }),
    'passed',
  );
  assert.equal(
    evaluatePostLogoutBrowserWsOutcome({
      sockets: [{ closed: true }],
      pageUrl: `${INSTANCE_ORIGIN}/chat/ses_1`,
      idpOrigin: IDP_ORIGIN,
    }),
    'passed',
  );

  assert.equal(sanitizeNetError('net::ERR_CONNECTION_RESET'), 'net::ERR_CONNECTION_RESET');
  assert.equal(
    sanitizeNetError(`Failed loading ${IDP_ORIGIN}/oauth/authorize?code=secret_code: net::ERR_ABORTED`),
    'net::ERR_ABORTED',
  );
  assert.equal(
    sanitizeNetError(`Load failed for ${INSTANCE_ORIGIN}/auth/callback?code=secret_code`),
    'network_or_connection',
  );
  assert.equal(sanitizeNetError(undefined), 'unknown');
}

export function runAllLogoutDiagnosticsChecks(): void {
  check500vs501BoundaryAndFreeze();
  checkOutOfOrderNewCommitBeforeOldPageErrorAndFailed();
  checkOutOfOrderNewDocRequestBeforeCommitRpc();
  checkPreviousDocLateCandidatesAfterConfirmation();
  checkHeaders304AndRedirects();
  checkPagehideCommitOrderUnknownAndSanitization();
  checkPostLogoutBrowserWsOutcomeAndNetError();
}
