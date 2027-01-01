import { Suspense, useCallback, useEffect, useRef, useState } from 'react';
import { Loader2 } from 'lucide-react';
import { useTranslation } from 'react-i18next';

import type { VaultRequest } from '@/context/ApiContext';
import { withCopy } from '@/i18n/surfaceCopy';
import { isChunkLoadError } from '@/lib/chunkLoadError';
import { lazyPage } from '@/lib/lazyPage';

import { Button } from './button';
import { Dialog, DialogContent, DialogTitle } from './dialog';
import { ErrorBoundary } from './error-boundary';
import type { ApprovalOutcome } from './vault-approval-card';

/** The approval dialog (and its protected-vault cryptography), fetched when a pending request card
 *  or bar first needs it (docs/plans/web-ui-first-load.md): the chat's first screen draws the
 *  request cards, not the modal approval workflow. */
export const LazyVaultApprovalDialog = lazyPage(() =>
  withCopy('vaults', () => import('./vault-approval-dialog')).then((module) => module.VaultApprovalDialog),
);

function ApprovalDialogLoading({
  onClose,
  onCaptureFocus,
}: {
  onClose: () => void;
  onCaptureFocus: (el: HTMLElement | null) => void;
}) {
  const { t } = useTranslation();
  return (
    <Dialog open onOpenChange={(next) => { if (!next) onClose(); }}>
      <DialogContent
        onOpenAutoFocus={() => {
          onCaptureFocus(document.activeElement instanceof HTMLElement ? document.activeElement : null);
        }}
      >
        <DialogTitle className="sr-only">{t('common.loading')}</DialogTitle>
        <div role="status" className="flex items-center gap-2 py-6 text-sm text-muted">
          <Loader2 className="size-4 animate-spin" />
          {t('common.loading')}
        </div>
      </DialogContent>
    </Dialog>
  );
}

function ApprovalDialogError({ error, onClose }: { error: unknown; onClose: () => void }) {
  const { t } = useTranslation();
  const chunkError = isChunkLoadError(error);
  return (
    <Dialog open onOpenChange={(next) => { if (!next) onClose(); }}>
      <DialogContent>
        <DialogTitle>{t(chunkError ? 'errorBoundary.chunkLoadTitle' : 'errorBoundary.title')}</DialogTitle>
        <p className="text-sm text-muted">{t(chunkError ? 'errorBoundary.chunkLoadBody' : 'errorBoundary.body')}</p>
        <div className="flex justify-end gap-2 pt-2">
          <Button type="button" variant="ghost" onClick={onClose}>{t('common.close')}</Button>
          <Button type="button" onClick={() => window.location.reload()}>{t('errorBoundary.reload')}</Button>
        </div>
      </DialogContent>
    </Dialog>
  );
}

/**
 * Lazy host for {@link VaultApprovalDialog}:
 * - Mounts nothing on first paint before the user opens a review.
 * - Shows a dismissible loading dialog while the chunk or `vaults` copy is in flight.
 * - On chunk/copy failure, shows a persistent error dialog with a Reload action instead of
 *   toast-and-close, and resets the boundary on close so a retry can succeed after a blip.
 * - Keeps the loaded dialog mounted after first open so closing runs Radix's exit transition
 *   and focus restoration (including when a loading fallback ran before the real dialog).
 */
export const VaultApprovalDialogHost: React.FC<{
  request: VaultRequest | null;
  ended?: boolean;
  onResolved: (outcome: ApprovalOutcome) => void;
  onClose: () => void;
}> = ({ request, ended, onResolved, onClose }) => {
  const [hasOpened, setHasOpened] = useState(request != null);
  const [attempt, setAttempt] = useState(0);
  const wasOpenRef = useRef(false);
  const fallbackFocusRef = useRef<HTMLElement | null>(null);

  const captureFocus = useCallback((el: HTMLElement | null) => {
    if (fallbackFocusRef.current == null) fallbackFocusRef.current = el;
  }, []);

  useEffect(() => {
    const isOpen = request != null;
    if (isOpen && !wasOpenRef.current) {
      setHasOpened(true);
    } else if (!isOpen && wasOpenRef.current) {
      const prev = fallbackFocusRef.current;
      fallbackFocusRef.current = null;
      if (prev) {
        // Mirror DialogContent's microtask focus return: if the loading fallback
        // ran before the real dialog mounted, the real dialog's FocusScope saw
        // the unmounted loading node rather than the Review button.
        queueMicrotask(() => {
          const focusedDialog = document.activeElement instanceof HTMLElement
            ? document.activeElement.closest('[role="dialog"][data-state="open"]')
            : null;
          if (!focusedDialog && prev.isConnected && (!document.activeElement || document.activeElement === document.body)) {
            prev.focus();
          }
        });
      }
    }
    wasOpenRef.current = isOpen;
  }, [request]);

  const handleErrorClose = useCallback(() => {
    LazyVaultApprovalDialog.reset();
    setHasOpened(false);
    setAttempt((n) => n + 1);
    onClose();
  }, [onClose]);

  const handleLoadingClose = useCallback(() => {
    setHasOpened(false);
    onClose();
  }, [onClose]);

  if (!hasOpened && request == null) return null;

  return (
    <ErrorBoundary
      key={attempt}
      variant="inline"
      fallback={({ error }) =>
        request != null ? <ApprovalDialogError error={error} onClose={handleErrorClose} /> : null
      }
    >
      <Suspense fallback={request != null ? <ApprovalDialogLoading onClose={handleLoadingClose} onCaptureFocus={captureFocus} /> : null}>
        <LazyVaultApprovalDialog request={request} ended={ended} onResolved={onResolved} onClose={onClose} />
      </Suspense>
    </ErrorBoundary>
  );
};
