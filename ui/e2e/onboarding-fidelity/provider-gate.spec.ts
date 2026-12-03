// PR-gating AUTH-SETUP-126 provider-gate behavior proofs (en @ 1440px).
// Nightly zh@390 and migration-decline helper live in provider-gate-nightly.spec.ts.
import { registerProviderGateFlowTests } from './providerGateSupport';

registerProviderGateFlowTests('en', 1440);
