import { DeferredMarkdown } from './ui/deferredMarkdown';
import { LazyImageViewerLightbox } from './ui/image-viewer-lightbox-lazy';
import { LazyVaultApprovalDialog } from './ui/vault-approval-dialog-lazy';
import { LazyVaultSecretDialog } from './ui/vault-secret-dialog-lazy';
import { LazyComposerHoldActiveCard, LazyComposerHoldActiveSurface } from './voice/ComposerHold';
import { LazyMainBotHoldActiveOverlay } from './voice/MainBotVoice';
import { DeferredMentionEditor } from './workbench/deferredMentionEditor';
import { LazyHostedToolRow } from './workbench/LazyHostedToolRow';

/**
 * The parts of shared components that load on demand (docs/plans/web-ui-first-load.md):
 * the chat composer's editor, the Markdown renderer, the image
 * lightbox, and the chat vault dialogs. In the app, the chat page and the first-screen
 * prefetch (src/routePages.ts) or request cards load them before they are drawn. Browser
 * fixtures and the design canvas render those components outside the app's routes, so they
 * load these first.
 */
export function loadDeferredParts(): Promise<void> {
  return Promise.all([
    DeferredMentionEditor.preload(),
    DeferredMarkdown.preload(),
    LazyImageViewerLightbox.preload(),
    LazyVaultApprovalDialog.preload(),
    LazyVaultSecretDialog.preload(),
    LazyComposerHoldActiveCard.preload(),
    LazyComposerHoldActiveSurface.preload(),
    LazyMainBotHoldActiveOverlay.preload(),
    LazyHostedToolRow.preload(),
  ]).then(() => undefined);
}
