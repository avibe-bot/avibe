import { lazyPage } from '../../lib/lazyPage';

/** The restore points of a chat, drawn only after a press on their entry (docs/plans/web-ui-first-load.md). */
export const LazyRestorePointsPanel = lazyPage(() => import('./RestorePointsPanel').then((m) => m.RestorePointsPanel));
