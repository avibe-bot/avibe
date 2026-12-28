import { useEffect, useState } from 'react';
import { CheckCircle2, KeyRound, Loader2 } from 'lucide-react';
import { useTranslation } from 'react-i18next';
import { badgeVariants } from './badge-variants';
import { LazyDialog } from './lazy-dialog';
import { LazyVaultSecretDialog } from './vault-secret-dialog-lazy';
import { useApi, type VaultRequest } from '@/context/ApiContext';
import { cn } from '@/lib/utils';

/**
 * Inline rendering of a `$<NAME>` dynamic-ask marker in an agent message.
 *
 * `readOnly` is for a read-only transcript (an archived session). Archiving EXPIRED the
 * session's provision requests, so an enabled Provide button would assert that an agent
 * is waiting for this secret when nothing is — the defect is the affordance claiming a
 * live request, not whether the write would land (it would: the value is a machine-scoped
 * vault secret and the server accepts it).
 *
 * Locked rather than hidden, matching how the quick-reply group resolves the same
 * tension: the card is also the transcript record of what the agent asked for, so it
 * stays legible while nothing about it is actionable. Split into its own branch so the
 * locked card mounts NO provide machinery at all — no request lookup, no dialog, no
 * vault write path to reach.
 */
export const SecretRequestCard: React.FC<{ name: string; requestId?: string; readOnly?: boolean }> = ({
  name,
  requestId,
  readOnly = false,
}) =>
  readOnly ? (
    <ExpiredSecretRequest name={name} />
  ) : (
    <LiveSecretRequest name={name} requestId={requestId} />
  );

/** The recorded ask on a read-only transcript: same badge, disabled, and the `title`
 *  states why (the session is archived, so the request has expired). */
const ExpiredSecretRequest: React.FC<{ name: string }> = ({ name }) => {
  const { t } = useTranslation();
  return (
    <button
      type="button"
      disabled
      title={t('vaults.request.expired')}
      className={cn(badgeVariants({ variant: 'warning' }), 'align-baseline font-medium opacity-60')}
    >
      <KeyRound className="mr-1 inline size-3" />
      {name} — {t('vaults.request.provide')}
    </button>
  );
};

/** The live ask: the badge opens the shared {@link VaultSecretDialog} (same dialog as the
 *  Vaults "Add" flow), so the provide experience is identical everywhere. Browser-side
 *  sealing happens in the form. */
const LiveSecretRequest: React.FC<{ name: string; requestId?: string }> = ({ name, requestId }) => {
  const { t } = useTranslation();
  const api = useApi();
  const [open, setOpen] = useState(false);
  const [fulfilled, setFulfilled] = useState(false);
  // Fetch the dialog's code once the badge is up, so opening it is not a wait.
  useEffect(() => { void LazyVaultSecretDialog.preload().catch(() => undefined); }, []);
  const [resolvedRequest, setResolvedRequest] = useState<VaultRequest | null>(null);
  const [requestLoaded, setRequestLoaded] = useState(false);
  const [requestAmbiguous, setRequestAmbiguous] = useState(false);

  useEffect(() => {
    if (!open) return;
    let alive = true;
    setRequestLoaded(false);
    setRequestAmbiguous(false);
    const loadRequest = requestId
      ? api.getVaultProvisionRequestById(requestId, { handleError: false })
      : api.getVaultProvisionRequest(name, { handleError: false });
    loadRequest
      .then((res) => {
        if (!alive) return;
        setResolvedRequest(res.request ?? null);
        setRequestAmbiguous(!requestId && Boolean('ambiguous' in res && res.ambiguous));
      })
      .catch(() => {
        if (!alive) return;
        setResolvedRequest(null);
        setRequestAmbiguous(false);
      })
      .finally(() => {
        if (alive) setRequestLoaded(true);
      });
    return () => {
      alive = false;
    };
  }, [api, name, open, requestId]);

  if (fulfilled) {
    return (
      <span data-not-words="" className={cn(badgeVariants({ variant: 'success' }), 'align-baseline font-medium')}>
        <CheckCircle2 className="mr-1 inline size-3" />
        {name} — {t('vaults.request.fulfilled')}
      </span>
    );
  }

  return (
    <>
      <button
        type="button"
        onClick={() => {
          LazyVaultSecretDialog.reset();
          setOpen(true);
        }}
        className={cn(badgeVariants({ variant: 'warning' }), 'cursor-pointer align-baseline font-medium')}
      >
        <KeyRound className="mr-1 inline size-3" />
        {name} — {t('vaults.request.provide')}
      </button>
      {open ? (
      <LazyDialog onFailed={() => setOpen(false)}>
      <LazyVaultSecretDialog
        open={open}
        onOpenChange={setOpen}
        name={name}
        request={resolvedRequest}
        notice={
          !requestLoaded ? (
            <div className="flex items-center gap-2 rounded-lg border border-edge bg-surface-2 px-3 py-2 text-sm text-muted shadow-elevation-0">
              <Loader2 className="size-4 animate-spin" />
              {t('common.loading')}
            </div>
          ) : requestAmbiguous ? (
            <div className="rounded-lg border border-edge bg-surface-2 px-3 py-2 text-sm text-muted shadow-elevation-0">
              {t('vaults.request.ambiguousProvision')}
            </div>
          ) : undefined
        }
        onCreated={() => {
          setFulfilled(true);
          setOpen(false);
        }}
      />
      </LazyDialog>
      ) : null}
    </>
  );
};
