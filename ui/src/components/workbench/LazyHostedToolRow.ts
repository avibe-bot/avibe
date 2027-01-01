import { withCopy } from '../../i18n/surfaceCopy';
import { lazyPage } from '../../lib/lazyPage';

/** A hosted tool call's card with its copy, drawn only inside an Agent's steps (docs/plans/web-ui-first-load.md). */
export const LazyHostedToolRow = lazyPage(() => withCopy('hosted', () => import('./HostedToolRow')).then((m) => m.HostedToolRow));
