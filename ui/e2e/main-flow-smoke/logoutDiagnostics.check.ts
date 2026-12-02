import assert from 'node:assert/strict';
import test from 'node:test';

import {
  classifyReferencedRoute,
  LogoutSubresourceDiagnostics,
  sanitizePathnameTemplate,
} from './logoutDiagnostics.ts';

const INSTANCE_ORIGIN = 'https://localhost:5443';
const IDP_ORIGIN = 'http://127.0.0.1:18080';

test('500ms vs 501ms candidate window boundary and point-in-time freeze on same initiating doc', () => {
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
  diag.markLogoutStarted();
  diag.recordRequestStart({
    requestKey: reqAt0,
    method: 'POST',
    rawUrl: `${INSTANCE_ORIGIN}/api/sessions/ses_alpha/mark-read`,
    phase: 'logout',
  });
  clockMs = 1500;
  diag.recordResponseHeaders({ requestKey: reqAt0, status: 200, rawUrl: `${INSTANCE_ORIGIN}/api/sessions/ses_alpha/mark-read` });
  diag.recordRequestFinished(reqAt0);

  // Page error at t=1500ms: 500ms (ended at 1000) and 0ms (ended at 1500) and in-flight are included;
  // 501ms (ended at 999) is strictly excluded.
  const errSnap = diag.recordPageError({
    phase: 'logout',
    rawPageUrl: `${INSTANCE_ORIGIN}/chat/ses_alpha`,
    errorName: 'TypeError',
    errorMessage: `Fetch API cannot load ${INSTANCE_ORIGIN}/api/sessions/ses_alpha/bootstrap due to access control checks.`,
  });

  // Mutating reqInFlight AFTER pageerror must NOT alter the frozen point-in-time snapshot.
  clockMs = 1550;
  diag.recordRequestFailed(reqInFlight, 'net::ERR_ABORTED');

  assert.equal(errSnap.causation_claimed, false);
  assert.equal(errSnap.candidate_count, 3);
  assert.deepEqual(
    errSnap.candidates.map((c) => ({
      route: c.route_template,
      state: c.state_at_pageerror,
      elapsed: c.elapsed_since_end_ms,
    })),
    [
      { route: '/api/sessions/:id/turn-state', state: 'completed', elapsed: 500 },
      { route: '/api/sessions/:id/bootstrap', state: 'in_flight', elapsed: null },
      { route: '/api/sessions/:id/mark-read', state: 'completed', elapsed: 0 },
    ],
  );

  // All requests on the logout doc, including pre-logout in-flight reqInFlight, are retained.
  const summary = diag.buildSnapshot();
  assert.equal(summary.logout_doc_subresource_requests.length, 4);
  const bootstrapRec = summary.logout_doc_subresource_requests.find((r) => r.route_template === '/api/sessions/:id/bootstrap');
  assert.equal(bootstrapRec?.started_before_logout, true);
  assert.equal(bootstrapRec?.outcome, 'failed');
  assert.equal(bootstrapRec?.failure_category, 'aborted_or_cancelled');
});

test('cross-document isolation, headers-received-not-ended, redirects, and zero/single candidate non-causation', () => {
  let clockMs = 100;
  const diag = new LogoutSubresourceDiagnostics({
    instanceOrigin: INSTANCE_ORIGIN,
    idpOrigin: IDP_ORIGIN,
    nowMonoMs: () => clockMs,
  });

  // Document 1: has an in-flight request and a recently ended request.
  diag.recordMainDocumentCommit({
    docKey: 'doc-1',
    pathname: '/chat/ses_1',
    origin: INSTANCE_ORIGIN,
    phase: 'turn_2',
  });
  const doc1InFlight = { id: 'doc1-inflight' };
  const doc1Ended = { id: 'doc1-ended' };
  diag.recordRequestStart({
    requestKey: doc1InFlight,
    method: 'GET',
    rawUrl: `${INSTANCE_ORIGIN}/api/sessions/ses_1/activity`,
    phase: 'turn_2',
  });
  diag.recordRequestStart({
    requestKey: doc1Ended,
    method: 'GET',
    rawUrl: `${INSTANCE_ORIGIN}/api/sessions/ses_1/queue`,
    phase: 'turn_2',
  });
  clockMs = 150;
  diag.recordResponseHeaders({ requestKey: doc1Ended, status: 200, rawUrl: `${INSTANCE_ORIGIN}/api/sessions/ses_1/queue` });
  diag.recordRequestFinished(doc1Ended);

  // Real main-document commit -> Document 2 (reload).
  clockMs = 200;
  diag.recordMainDocumentCommit({
    docKey: 'doc-2',
    pathname: '/chat/ses_1',
    origin: INSTANCE_ORIGIN,
    phase: 'reload',
  });

  // Zero-candidate pageerror on doc 2 must NOT pick up doc 1's in-flight or 50ms-ago requests.
  const zeroSnap = diag.recordPageError({
    phase: 'reload',
    rawPageUrl: `${INSTANCE_ORIGIN}/chat/ses_1`,
    errorName: 'TypeError',
    errorMessage: 'Fetch API cannot load https://localhost:5443/api/sessions/ses_1/activity due to access control checks.',
  });
  assert.equal(zeroSnap.doc_id, 2);
  assert.equal(zeroSnap.candidate_count, 0);
  assert.deepEqual(zeroSnap.candidates, []);
  assert.equal(zeroSnap.causation_claimed, false);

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
  assert.equal(singleSnap.candidate_count, 1);
  assert.equal(singleSnap.causation_claimed, false);
  assert.equal(singleSnap.candidates[0]?.state_at_pageerror, 'headers_received_body_in_flight');
  assert.equal(singleSnap.candidates[0]?.body_completed, false);
  assert.equal(singleSnap.candidates[0]?.ended_mono_ms, null);
  assert.equal(singleSnap.candidates[0]?.elapsed_since_end_ms, null);

  // Finish reqHeadersOnly so next check focuses on redirect behavior.
  clockMs = 1200;
  diag.recordRequestFinished(reqHeadersOnly);

  // Redirect to synthetic IdP origin: records status + target origin class without raw Location URL.
  clockMs = 1900;
  diag.markLogoutStarted();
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
    errorMessage: 'Fetch API cannot load https://localhost:5443/api/sessions/ses_1/turn-state due to access control checks.',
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
  assert.equal(childCand?.initiator_doc_id, 2);
});

test('pagehide vs next real main-document commit order, unknown fallbacks, and strict sensitive-field sanitization', () => {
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

  // Before any commit, pageerror reports unknown doc_id and does not guess candidates.
  const preCommitErr = diag.recordPageError({
    phase: 'login',
    rawPageUrl: `${INSTANCE_ORIGIN}/`,
    errorName: 'TypeError',
    errorMessage: secretErrText,
  });
  assert.equal(preCommitErr.doc_id, 'unknown');
  assert.equal(preCommitErr.candidate_capture_status, 'unknown_initiator_doc');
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
  diag.markLogoutStarted();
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
  clockMs = 780;
  diag.recordMainDocumentCommit({
    docKey: 'next_doc_key_888',
    pathname: '/oauth/authorize',
    origin: IDP_ORIGIN,
    phase: 'logout',
  });

  const snap = diag.buildSnapshot();
  assert.equal(snap.logout_old_doc_id, 1);
  assert.notEqual(snap.old_doc_pagehide, 'unknown');
  assert.notEqual(snap.next_main_document_commit, 'unknown');
  assert.equal(snap.old_doc_pagehide_vs_next_commit, 'pagehide_before_next_commit');
  if (snap.old_doc_pagehide !== 'unknown' && snap.next_main_document_commit !== 'unknown') {
    assert.equal(snap.old_doc_pagehide.doc_id, 1);
    assert.equal(snap.next_main_document_commit.doc_id, 2);
    assert.equal(snap.next_main_document_commit.origin_class, 'synthetic_idp_origin');
  }
  const logoutErr = snap.page_error_snapshots[1];
  assert.equal(logoutErr?.relative_to_old_doc_pagehide, 'before');
  assert.equal(logoutErr?.relative_to_next_main_document_commit, 'before');
  assert.equal(logoutErr?.referenced_route_template, '/api/sessions/:id/draft');
  assert.equal(logoutErr?.has_stack, true);

  // Missing pagehide / missing next commit must serialize explicitly as 'unknown'.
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
  missingDiag.markLogoutStarted();
  const missingSnap = missingDiag.buildSnapshot();
  assert.equal(missingSnap.old_doc_pagehide, 'unknown');
  assert.equal(missingSnap.next_main_document_commit, 'unknown');
  assert.equal(missingSnap.old_doc_pagehide_vs_next_commit, 'unknown');

  // Sanitization check: ZERO raw session IDs, query tokens, cookies, raw URLs, raw error text, or internal keys.
  const serialized = JSON.stringify(snap);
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

  // Allowlist helper checks.
  assert.equal(sanitizePathnameTemplate(`/api/sessions/${secretSessionId}/turn-state`), '/api/sessions/:id/turn-state');
  assert.equal(sanitizePathnameTemplate(`/api/sessions/${secretSessionId}/unlisted-leaf`), '/api/sessions/:id/other-subresource');
  assert.equal(
    classifyReferencedRoute(`Fetch API cannot load ${INSTANCE_ORIGIN}/api/sessions/${secretSessionId}/turn-state?x=1 due to access control checks.`),
    '/api/sessions/:id/turn-state',
  );
});
