// Nightly AUTH-SETUP-126 zh@390 locale/viewport alignment and en helper check.
import { registerDeclineMigrationHelperTest, registerProviderGateFlowTests } from './providerGateSupport';

registerDeclineMigrationHelperTest('en');
registerProviderGateFlowTests('zh', 390);
