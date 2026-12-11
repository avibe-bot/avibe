import { lazyPage } from '../../lib/lazyPage';

/** A reply's Markdown preview: the Markdown renderer loads with the chat page, not
 *  the entry, and the first-screen prefetch (routePages.ts) has it ready before a hover. */
export const DeferredInboxPreview = lazyPage(() => import('./InboxPreview').then((m) => m.InboxPreview));
