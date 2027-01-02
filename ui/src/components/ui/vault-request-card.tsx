import { createContext, useCallback, useContext, useEffect, useMemo, useState } from 'react';
import type { ReactNode } from 'react';
import { ArrowRight, ExternalLink, KeyRound, LockKeyhole, PenTool, Trash2, Wallet } from 'lucide-react';
import { useTranslation } from 'react-i18next';

import type { VaultRequest } from '@/context/ApiContext';
import { openVaultsInBrowser, useVaultPasskeyHandoff } from '@/lib/vaultBrowserHandoff';
import { vaultApprovalNeedsPasskey } from '@/lib/vaultRequestPlacement';
import { vaultRequestNeedsFullRead } from '@/lib/vaultFullRequest';
import { partitionTags } from '@/lib/vaultTags';
import { onePasswordMemberOrigin } from '@/lib/vaultOnePassword';
import { isTemporaryVaultRequest, temporaryVaultRequestMinutes } from '@/lib/vaultTemporary';
import { Badge } from './badge';
import { Button } from './button';
import { LazyDialog } from './lazy-dialog';
import { LazyVaultApprovalDialog, VaultApprovalDialogHost } from './vault-approval-dialog-lazy';
import { LazyVaultSecretDialog } from './vault-secret-dialog-lazy';

type RequestType = 'access' | 'sign' | 'provision' | 'delete';

function requestType(request: VaultRequest): RequestType {
  const t = (request.card as { request_type?: string } | null)?.request_type ?? request.request_type;
  return t === 'sign' || t === 'provision' || t === 'delete' ? t : 'access';
}

type OpenProvisionDialog = (request: VaultRequest) => void;

type VaultProvisionDialogContextValue = {
  open: OpenProvisionDialog;
  isDismissed: (requestId: string) => boolean;
};

const VaultProvisionDialogContext = createContext<VaultProvisionDialogContextValue | null>(null);

export const VaultProvisionDialogProvider: React.FC<{
  requests: VaultRequest[];
  onResolved: () => void;
  onProvisionRequestHidden?: (requestId: string) => void;
  onProvisionRequestDenied?: (requestId: string) => Promise<boolean | void> | boolean | void;
  disabled?: boolean;
  children: ReactNode;
}> = ({ requests, onResolved, onProvisionRequestHidden, onProvisionRequestDenied, disabled = false, children }) => {
  const [activeRequestId, setActiveRequestId] = useState<string | null>(null);
  const [dismissedRequestIds, setDismissedRequestIds] = useState<Set<string>>(() => new Set());
  const openProvisionDialog = useCallback((request: VaultRequest) => {
    setActiveRequestId(request.id);
  }, []);
  const dismissProvisionDialog = useCallback((requestId: string) => {
    setActiveRequestId(null);
    onProvisionRequestHidden?.(requestId);
    setDismissedRequestIds((current) => {
      if (current.has(requestId)) return current;
      return new Set(current).add(requestId);
    });
  }, [onProvisionRequestHidden]);
  const denyProvisionDialog = useCallback(async (requestId: string) => {
    if (!onProvisionRequestDenied) return false;
    const result = await onProvisionRequestDenied(requestId);
    if (result === false) return false;
    setActiveRequestId(null);
    onProvisionRequestHidden?.(requestId);
    setDismissedRequestIds((current) => {
      if (current.has(requestId)) return current;
      return new Set(current).add(requestId);
    });
    onResolved();
    return true;
  }, [onProvisionRequestDenied, onProvisionRequestHidden, onResolved]);
  const activeRequest = useMemo(
    () => requests.find((request) => request.id === activeRequestId && requestType(request) === 'provision'),
    [activeRequestId, requests],
  );

  const isDismissed = useCallback(
    (id: string) => dismissedRequestIds.has(id),
    [dismissedRequestIds],
  );
  const contextValue = useMemo<VaultProvisionDialogContextValue | null>(
    () => (disabled ? null : { open: openProvisionDialog, isDismissed }),
    [disabled, openProvisionDialog, isDismissed],
  );

  return (
    <VaultProvisionDialogContext.Provider value={contextValue}>
      {children}
      {activeRequest ? (
        <LazyDialog onFailed={() => setActiveRequestId(null)}>
        <LazyVaultSecretDialog
          open={!disabled}
          onOpenChange={(open) => {
            if (!open) setActiveRequestId(null);
          }}
          request={activeRequest}
          onCancel={() => dismissProvisionDialog(activeRequest.id)}
          onDeny={onProvisionRequestDenied ? () => denyProvisionDialog(activeRequest.id) : undefined}
          onCreated={() => {
            onProvisionRequestHidden?.(activeRequest.id);
            setActiveRequestId(null);
            onResolved();
          }}
        />
        </LazyDialog>
      ) : null}
    </VaultProvisionDialogContext.Provider>
  );
};

/**
 * One pending vault request rendered as an inline chat card (ui/design: vault/chat-requests/cards). Provision opens
 * the shared {@link VaultSecretDialog}; access / sign open the shared {@link VaultApprovalDialog}
 * — the same dialogs the Vaults page uses. `onResolved` lets the container refresh its list.
 */
export const VaultRequestCard: React.FC<{ request: VaultRequest; onResolved: () => void }> = ({ request, onResolved }) => {
  const { t } = useTranslation();
  const [open, setOpen] = useState(false);
  const type = useMemo(() => requestType(request), [request]);
  const provisionDialog = useContext(VaultProvisionDialogContext);
  const externallyOwnedProvision = type === 'provision' && provisionDialog !== null;
  // Fetch the dialog's code once the card is up, so opening it is not a wait.
  useEffect(() => {
    if (type === 'provision') void LazyVaultSecretDialog.preload().catch(() => undefined);
    else void LazyVaultApprovalDialog.preload().catch(() => undefined);
  }, [type]);
  const card = (request.card ?? {}) as {
    kind?: string;
    protection?: string;
    secret_names?: string[];
    protected_secret_names?: string[];
    source_selector?: { env?: string[]; env_from?: string[]; tags?: string[] };
    grant_options?: Array<{
      member_fields?: Array<{
        name?: string;
        onepassword?: { title?: string; vault_title?: string } | null;
      }>;
    }>;
  };
  const isTemporary = type === 'provision' && isTemporaryVaultRequest(request);
  const temporaryMinutes = isTemporary ? temporaryVaultRequestMinutes(request) : null;
  // A summary row has no card; it names the tier itself.
  const isProtected = !isTemporary && (card.protection === 'protected' || (card.protected_secret_names?.length ?? 0) > 0 || request.protection === 'protected');
  // An approval that needs a passkey this app can't use is reviewed once, in the browser, instead
  // of in a dialog that could only send it there.
  const handoff = useVaultPasskeyHandoff();
  const reviewInBrowser = type !== 'provision' && handoff !== null && vaultApprovalNeedsPasskey(request);
  // A selector-based access request matches multiple secrets, so `secret_name` is null and the
  // members/selector live on the card. Fall back to those so the card is never nameless.
  const { name, extra } = useMemo(() => {
    if (request.secret_name) return { name: request.secret_name, extra: 0 };
    // A proof-free summary names nothing; the details come with the full request on Review.
    if (vaultRequestNeedsFullRead(request)) return { name: t('vaults.requests.detailsOnReview'), extra: 0 };
    const names = card.secret_names ?? [];
    if (names.length) return { name: names[0], extra: names.length - 1 };
    const selector = card.source_selector ?? {};
    const { tags, skills } = partitionTags(selector.tags);
    const envFromName = (selector.env_from ?? [])[0];
    const token = skills[0]
      ? `skill:${skills[0]}`
      : tags[0]
        ? `#${tags[0]}`
        : (selector.env ?? [])[0] ?? (envFromName ? t('vaults.approval.sourceEnvFrom', { name: envFromName }) : undefined);
    return { name: token ?? '', extra: 0 };
  }, [request, card, t]);

  const primaryOrigin = useMemo(
    () =>
      vaultRequestNeedsFullRead(request)
        ? null
        : onePasswordMemberOrigin(card.grant_options, request.secret_name ?? card.secret_names?.[0]),
    [card.grant_options, card.secret_names, request],
  );

  const meta =
    type === 'provision'
      ? {
          icon: <KeyRound className="size-4" />,
          tint: 'bg-accent/15 text-accent-ink',
          title: isTemporary ? t('vaults.request.tempTitle') : t('vaults.request.title'),
          action: t('vaults.requests.provideAction'),
        }
      : type === 'sign'
        ? { icon: <PenTool className="size-4" />, tint: 'bg-violet/15 text-violet-ink', title: t('vaults.approval.signTitle'), action: t('vaults.requests.review') }
        : type === 'delete'
          ? { icon: <Trash2 className="size-4" />, tint: 'bg-destructive/15 text-destructive-ink', title: t('vaults.approval.deleteTitle'), action: t('vaults.requests.review') }
        : { icon: <LockKeyhole className="size-4" />, tint: 'bg-gold/15 text-gold-ink', title: t('vaults.approval.accessTitle'), action: t('vaults.requests.review') };

  if (type === 'provision' && provisionDialog?.isDismissed(request.id)) return null;

  return (
    <>
      <div className="flex items-center gap-3 rounded-xl border border-edge bg-surface px-3.5 py-3 shadow-elevation-0">
        <div className={`flex size-9 shrink-0 items-center justify-center rounded-lg ${meta.tint}`}>{meta.icon}</div>
        <div className="flex min-w-0 flex-1 flex-col gap-0.5">
          <span className="text-[12px] text-muted">{meta.title}</span>
          <div className="flex flex-wrap items-center gap-1.5">
            <span className="truncate font-mono text-[13px] font-semibold text-foreground">{name}</span>
            {primaryOrigin ? (
              <span className="min-w-0 max-w-full truncate text-xs text-muted">
                {t('vaults.onepassword.approvalOrigin', { title: primaryOrigin.title, vault: primaryOrigin.vaultTitle })}
              </span>
            ) : null}
            {extra > 0 ? <Badge variant="secondary">+{extra}</Badge> : null}
            {isTemporary && temporaryMinutes != null ? (
              <Badge variant="success">{t('vaults.requests.tempDuration', { minutes: temporaryMinutes })}</Badge>
            ) : null}
            {isProtected ? <Badge variant="warning">{t('vaults.protected')}</Badge> : null}
            {card.kind === 'keypair' || (type === 'sign' && vaultRequestNeedsFullRead(request)) ? (
              <Badge variant="outline" className="gap-1 border-violet/40 bg-violet-soft text-violet-ink">
                <Wallet className="size-3" />
                {t('vaults.signing')}
              </Badge>
            ) : null}
          </div>
        </div>
        <Button
          size="sm"
          className="shrink-0"
          onClick={() => {
            if (reviewInBrowser) openVaultsInBrowser({ kind: 'request', requestId: request.id });
            else if (externallyOwnedProvision) {
              LazyVaultSecretDialog.reset();
              provisionDialog.open(request);
            } else {
              if (type === 'provision') LazyVaultSecretDialog.reset();
              else LazyVaultApprovalDialog.reset();
              setOpen(true);
            }
          }}
        >
          {reviewInBrowser ? t('vaults.requests.reviewInBrowser') : meta.action}
          {reviewInBrowser ? <ExternalLink className="size-3.5" /> : <ArrowRight className="size-3.5" />}
        </Button>
      </div>

      {type === 'provision' && !externallyOwnedProvision ? (
        open ? (
          <LazyDialog onFailed={() => setOpen(false)}>
            <LazyVaultSecretDialog
              open={open}
              onOpenChange={setOpen}
              request={request}
              onCreated={() => {
                setOpen(false);
                onResolved();
              }}
            />
          </LazyDialog>
        ) : null
      ) : type !== 'provision' ? (
        <VaultApprovalDialogHost
          request={open ? request : null}
          onResolved={() => {
            setOpen(false);
            onResolved();
          }}
          onClose={() => setOpen(false)}
        />
      ) : null}
    </>
  );
};
