import test from 'node:test';

import {
  check500vs501BoundaryAndFreeze,
  checkHeaders304AndRedirects,
  checkOutOfOrderNewCommitBeforeOldPageErrorAndFailed,
  checkOutOfOrderNewDocRequestBeforeCommitRpc,
  checkPagehideCommitOrderUnknownAndSanitization,
  checkPreviousDocLateCandidatesAfterConfirmation,
} from './logoutDiagnosticsChecks.ts';

test('500ms vs 501ms candidate window boundary and point-in-time freeze on single document', () => {
  check500vs501BoundaryAndFreeze();
});

test('out-of-order: new commit RPC arrives first; old-doc requestfailed and pageerror arrive after', () => {
  checkOutOfOrderNewCommitBeforeOldPageErrorAndFailed();
});

test('out-of-order: new-doc request arrives before new-doc commit RPC', () => {
  checkOutOfOrderNewDocRequestBeforeCommitRpc();
});

test('post-confirmation previous_doc_possible_late candidates (in-flight, 500/501, clean zero, earlier doc excluded)', () => {
  checkPreviousDocLateCandidatesAfterConfirmation();
});

test('headers-received-not-ended, 304 non-redirect, true redirects, and single/failed non-causation', () => {
  checkHeaders304AndRedirects();
});

test('pagehide vs next real main-document commit arrival order, unknown fallbacks, and strict sanitization', () => {
  checkPagehideCommitOrderUnknownAndSanitization();
});
