import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { KeyRound, MailQuestionMark } from 'lucide-react';
import { useTranslation } from 'react-i18next';

import { cn } from '@/lib/utils';
import type { MailCheckCard, VaultRequest } from '@/context/ApiContext';
import { openVaultsInBrowser, useVaultPasskeyHandoff } from '@/lib/vaultBrowserHandoff';
import { isVaultApprovalRequest, vaultApprovalNeedsPasskey } from '@/lib/vaultRequestPlacement';
import { buttonVariants } from './button-variants';
import { Dialog, DialogContent, DialogDescription, DialogTitle } from './dialog';
import { MailCorrespondentCheck } from './mail-correspondent-check';
import { LazyVaultApprovalDialog, VaultApprovalDialogHost } from './vault-approval-dialog-lazy';
import { VaultRequestCard } from './vault-request-card';

/**
 * In-scroll list of the pending request cards that belong at the end of the chat transcript
 * (ui/design: vault/chat-requests/cards): approvals, plus provision forms still waiting for their turn's reply. The
 * caller decides which requests belong here. Each APPROVAL card is observed individually so the
 * floating bar reflects exactly which approvals have scrolled off-viewport; a provision form
 * never enters that bar.
 */
export const VaultChatRequests: React.FC<{
  requests: VaultRequest[];
  onResolved: () => void;
  onOffscreenApprovalsChange?: (offscreen: VaultRequest[]) => void;
}> = ({ requests, onResolved, onOffscreenApprovalsChange }) => {
  const approvalRequests = useMemo(() => requests.filter(isVaultApprovalRequest), [requests]);
  const cardRefs = useRef<Map<string, HTMLElement>>(new Map());
  const offscreen = useRef<Set<string>>(new Set());

  const report = useCallback(() => {
    onOffscreenApprovalsChange?.(approvalRequests.filter((request) => offscreen.current.has(request.id)));
  }, [approvalRequests, onOffscreenApprovalsChange]);

  // Observe each approval card; an approval is "off-screen" when its own card doesn't intersect.
  useEffect(() => {
    if (!onOffscreenApprovalsChange) return;
    const observer = new IntersectionObserver(
      (entries) => {
        for (const entry of entries) {
          const id = (entry.target as HTMLElement).dataset.requestId;
          if (!id) continue;
          if (entry.isIntersecting) offscreen.current.delete(id);
          else offscreen.current.add(id);
        }
        report();
      },
      { threshold: 0 },
    );
    cardRefs.current.forEach((el) => observer.observe(el));
    return () => observer.disconnect();
  }, [approvalRequests, onOffscreenApprovalsChange, report]);

  // Drop stale ids for resolved/removed requests, then re-report.
  useEffect(() => {
    const ids = new Set(approvalRequests.map((request) => request.id));
    for (const id of [...offscreen.current]) if (!ids.has(id)) offscreen.current.delete(id);
    report();
  }, [approvalRequests, report]);

  if (requests.length === 0) return null;
  return (
    <div className="flex flex-col gap-2">
      {requests.map((request) => (
        <div
          key={request.id}
          data-request-id={request.id}
          ref={
            isVaultApprovalRequest(request)
              ? (el) => {
                  if (el) cardRefs.current.set(request.id, el);
                  else cardRefs.current.delete(request.id);
                }
              : undefined
          }
        >
          <VaultRequestCard request={request} onResolved={onResolved} />
        </div>
      ))}
    </div>
  );
};

/**
 * Floating approval bar (ui/design: vault/chat-requests/cards). The bar shows above the composer for approval (access /
 * sign) requests whose in-scroll card has scrolled off-viewport, so a waiting approval is never
 * missed; clicking opens the oldest off-screen one in the shared approval dialog.
 *
 * `offscreen` drives the bar; `pending` is the full pending-approval set and governs the dialog's
 * lifetime — the dialog stays open while its request is still pending even if the card scrolls
 * back into view (leaving `offscreen`), and closes only once the request truly resolves/expires.
 */
export const VaultApprovalFloat: React.FC<{
  offscreen: VaultRequest[];
  pending: VaultRequest[];
  onResolved: () => void;
  offscreenMailChecks?: MailCheckCard[];
  pendingMailChecks?: MailCheckCard[];
  onFocusMailCheck?: (check: MailCheckCard) => boolean;
}> = ({
  offscreen,
  pending,
  onResolved,
  offscreenMailChecks = [],
  pendingMailChecks = [],
  onFocusMailCheck,
}) => {
  const { t } = useTranslation();
  const [reviewing, setReviewing] = useState<VaultRequest | null>(null);
  const [dialogMailInstanceId, setDialogMailInstanceId] = useState<string | null>(null);

  // Close the dialog only when its request is no longer pending (resolved elsewhere / expired) —
  // NOT merely because its card scrolled back on-screen. A stale approve/deny would 4xx.
  useEffect(() => {
    if (reviewing && !pending.some((approval) => approval.id === reviewing.id)) setReviewing(null);
  }, [pending, reviewing]);

  const dialogMailCheck = useMemo(
    () => (dialogMailInstanceId ? pendingMailChecks.find((c) => c.instance_id === dialogMailInstanceId) ?? null : null),
    [dialogMailInstanceId, pendingMailChecks],
  );
  useEffect(() => {
    if (dialogMailInstanceId && !dialogMailCheck) setDialogMailInstanceId(null);
  }, [dialogMailCheck, dialogMailInstanceId]);

  useEffect(() => {
    if (offscreen.length > 0) void LazyVaultApprovalDialog.preload().catch(() => undefined);
  }, [offscreen.length]);

  const oldestOffscreen = offscreen.length > 0 ? offscreen[offscreen.length - 1] : null;
  const oldestOffscreenMail = offscreenMailChecks.length > 0 ? offscreenMailChecks[0] : null;
  const handoff = useVaultPasskeyHandoff();
  const reviewInBrowser = oldestOffscreen != null && handoff !== null && vaultApprovalNeedsPasskey(oldestOffscreen);
  return (
    <>
      {oldestOffscreen || oldestOffscreenMail ? (
        <div className="mx-3 mb-1 flex flex-col gap-1.5">
          {oldestOffscreen ? (
            <button
              type="button"
              onClick={() => {
                if (reviewInBrowser) openVaultsInBrowser({ kind: 'request', requestId: oldestOffscreen.id });
                else {
                  LazyVaultApprovalDialog.reset();
                  setReviewing(oldestOffscreen);
                }
              }}
              className="flex w-full items-center gap-2.5 rounded-xl border border-gold/40 bg-gold/[0.08] px-3 py-2.5 text-left transition-colors hover:bg-gold/[0.12]"
            >
              <span className="flex size-7 shrink-0 items-center justify-center rounded-lg bg-gold/15 text-gold-ink">
                <KeyRound className="size-4" />
              </span>
              <span className="min-w-0 flex-1 truncate text-[12.5px] font-medium text-foreground">
                {t('vaults.chat.floatApprovals', { count: offscreen.length })}
              </span>
              {/* Decorative pill — the whole bar is the button, so this must not be interactive. */}
              <span className={cn(buttonVariants({ size: 'sm' }), 'pointer-events-none shrink-0')} aria-hidden="true">
                {reviewInBrowser ? t('vaults.requests.reviewInBrowser') : t('vaults.requests.review')}
              </span>
            </button>
          ) : null}
          {oldestOffscreenMail ? (
            <button
              type="button"
              onClick={() => {
                const focused = onFocusMailCheck?.(oldestOffscreenMail) ?? false;
                if (!focused) setDialogMailInstanceId(oldestOffscreenMail.instance_id);
              }}
              className="flex w-full items-center gap-2.5 rounded-xl border border-gold/40 bg-gold/[0.08] px-3 py-2.5 text-left transition-colors hover:bg-gold/[0.12]"
            >
              <span className="flex size-7 shrink-0 items-center justify-center rounded-lg bg-gold/15 text-gold-ink">
                <MailQuestionMark className="size-4" aria-hidden="true" />
              </span>
              <span className="min-w-0 flex-1 truncate text-[12.5px] font-medium text-foreground">
                {t('mailCheck.floatPending', { count: offscreenMailChecks.length })}
              </span>
              <span className={cn(buttonVariants({ size: 'sm' }), 'pointer-events-none shrink-0')} aria-hidden="true">
                {t('mailCheck.floatView')}
              </span>
            </button>
          ) : null}
        </div>
      ) : null}
      <VaultApprovalDialogHost
        request={reviewing}
        onResolved={() => {
          setReviewing(null);
          onResolved();
        }}
        onClose={() => setReviewing(null)}
      />
      {dialogMailCheck ? (
        <Dialog open onOpenChange={(open) => { if (!open) setDialogMailInstanceId(null); }}>
          <DialogContent className="max-w-lg p-4">
            <DialogTitle className="sr-only">{t('mailCheck.title')}</DialogTitle>
            <DialogDescription className="sr-only">{dialogMailCheck.address}</DialogDescription>
            <MailCorrespondentCheck check={dialogMailCheck} surface="chat" />
          </DialogContent>
        </Dialog>
      ) : null}
    </>
  );
};
