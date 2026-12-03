// Nightly Chromium layout stability guard for Save-blur button position
// (|Δy| < 1px). Data persistence without pixel assertions runs in PR-gating
// entry.spec.ts.
import { registerSaveBlurTests, registerTimelineCleanup } from './entrySupport';

registerTimelineCleanup();
registerSaveBlurTests({ assertStableY: true });
