import test from 'node:test';

import {
  check500vs501BoundaryAndFreeze,
  checkCrossDocHeaders304AndRedirects,
  checkOutOfOrderNewCommitBeforeOldPageErrorAndFailed,
  checkOutOfOrderNewDocRequestBeforeCommitRpc,
  checkPagehideCommitOrderUnknownAndSanitization,
} from './logoutDiagnosticsChecks.ts';

test('500ms vs 501ms candidate window boundary and point-in-time freeze on same proven doc', () => {
  check500vs501BoundaryAndFreeze();
});

test('out-of-order: new commit RPC arrives first; old-doc requestfailed and pageerror arrive after', () => {
  checkOutOfOrderNewCommitBeforeOldPageErrorAndFailed();
});

test('out-of-order: new-doc request arrives before new-doc commit RPC', () => {
  checkOutOfOrderNewDocRequestBeforeCommitRpc();
});

test('cross-document isolation, headers-received-not-ended, 304 non-redirect, true redirects, and zero/single non-causation', () => {
  checkCrossDocHeaders304AndRedirects();
});

test('pagehide vs next real main-document commit arrival order, unknown fallbacks, and strict sanitization', () => {
  checkPagehideCommitOrderUnknownAndSanitization();
});
