// PR-gating desktop setup/Hub take-over proof (narrow 390px viewport runs in
// nightly hub-ownership-narrow.spec.ts).
import { registerHubOwnershipTest } from './hubOwnershipSupport';

registerHubOwnershipTest(1200);
