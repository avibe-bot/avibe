import { useCallback, useEffect, useId, useMemo, useState } from 'react';
import { AlarmClock, CheckSquare, ChevronDown, Clock, ExternalLink, Inbox, KeyRound, Trash2, Wallet } from 'lucide-react';
import { useTranslation } from 'react-i18next';

import { useApi, type PendingDeviceRequest, type VaultRequest } from '@/context/ApiContext';
import { useToast } from '@/context/ToastContext';
import { isChunkLoadError } from '@/lib/chunkLoadError';
import { hasNativeCapability, nativeDeviceOpenRequest } from '@/lib/native';
import { cn } from '@/lib/utils';
import { openVaultsInBrowser, useVaultPasskeyHandoff } from '@/lib/vaultBrowserHandoff';
import { vaultErrorMessage } from '@/lib/vaultErrors';
import { readFullVaultRequest, vaultRequestNeedsFullRead } from '@/lib/vaultFullRequest';
import {
  useVaultPendingRequestsOpen,
  vaultRequestReviewType,
  type VaultPendingRequestsSurface,
} from '@/lib/vaultPendingRequests';
import { vaultApprovalNeedsPasskey } from '@/lib/vaultRequestPlacement';
import { isTemporaryVaultRequest, temporaryVaultRequestMinutes } from '@/lib/vaultTemporary';

import { Badge } from './badge';
import { Button } from './button';
import { LazyDialog } from './lazy-dialog';
import type { ApprovalOutcome } from './vault-approval-card';
import { LazyVaultApprovalDialog, VaultApprovalDialogHost } from './vault-approval-dialog-lazy';
import { vaultRequestSessionDisplay } from './vault-request-session';
import { VaultRequestSessionLink } from './vault-request-session-link';
import { LazyVaultSecretDialog } from './vault-secret-dialog-lazy';

/** A compact pending-request row: who is asking, for what, with a Review action. */
const RequestRow: React.FC<{ request: VaultRequest; onReview: (request: VaultRequest) => void }> = ({ request: r, onReview }) => {
  const { t } = useTranslation();
  const card = (r.card ?? {}) as { request_type?: string; kind?: string; protection?: string; session_id?: string };
  const type = vaultRequestReviewType(r);
  const isSign = type === 'sign';
  const isProvision = type === 'provision';
  const isDelete = type === 'delete';
  const isTemporary = isProvision && isTemporaryVaultRequest(r);
  const temporaryMinutes = isTemporary ? temporaryVaultRequestMinutes(r) : null;
  // A summary row has no card; it names the tier itself.
  const isProtected = !isTemporary && (card.protection === 'protected' || r.protection === 'protected');
  const Icon = isDelete ? Trash2 : isSign || card.kind === 'keypair' ? Wallet : KeyRound;
  const session = vaultRequestSessionDisplay(r);
  const handoff = useVaultPasskeyHandoff();
  const reviewInBrowser = !isProvision && handoff !== null && vaultApprovalNeedsPasskey(r);
  return (
    <div className="flex flex-col gap-2 rounded-xl border border-gold/40 bg-gold/[0.06] px-3.5 py-2.5 sm:flex-row sm:items-center sm:gap-3.5 sm:px-4 sm:py-3">
      <div className="flex min-w-0 flex-1 items-start gap-3 sm:items-center sm:gap-3.5">
        <div className="flex size-9 shrink-0 items-center justify-center rounded-lg bg-gold/10 text-gold-ink">
          <Icon className="size-4" />
        </div>
        <div className="flex min-w-0 flex-1 flex-col gap-1">
          <div className="flex flex-wrap items-center gap-x-2 gap-y-1">
            <span className="min-w-0 truncate font-mono text-sm font-semibold">{r.secret_name ?? (vaultRequestNeedsFullRead(r) ? t('vaults.requests.detailsOnReview') : '')}</span>
            <Badge variant="info">
              {isProvision ? t('vaults.requests.provision') : isSign ? t('vaults.requests.sign') : isDelete ? t('vaults.requests.delete') : t('vaults.requests.access')}
            </Badge>
            {isTemporary && temporaryMinutes != null ? (
              <Badge variant="success">{t('vaults.requests.tempDuration', { minutes: temporaryMinutes })}</Badge>
            ) : null}
            {isProtected ? <Badge variant="warning">{t('vaults.protected')}</Badge> : null}
          </div>
          <span className="flex min-w-0 items-center gap-1.5 text-xs text-muted">
            <Clock className="size-3 shrink-0" />
            <span className="shrink-0">{isProvision ? t('vaults.requests.waitingForValue') : t('vaults.requests.waiting')}</span>
            {session ? (
              <>
                <span aria-hidden className="size-[3px] shrink-0 rounded-full bg-current" />
                <VaultRequestSessionLink session={session} />
              </>
            ) : null}
          </span>
        </div>
      </div>
      <div className="flex shrink-0 items-center justify-end pl-12 sm:ml-auto sm:pl-0">
        {reviewInBrowser ? (
          <Button size="sm" onClick={() => openVaultsInBrowser({ kind: 'request', requestId: r.id })}>
            {t('vaults.requests.reviewInBrowser')}
            <ExternalLink className="size-3.5" />
          </Button>
        ) : (
          <Button size="sm" onClick={() => onReview(r)}>
            {isProvision ? t('vaults.requests.provideAction') : t('vaults.requests.review')}
          </Button>
        )}
      </div>
    </div>
  );
};

function formatPendingScheduleTime(fireAt: string, timeZone: string, lang: string, todayLabel: string, tomorrowLabel: string): string {
  const target = new Date(fireAt);
  if (Number.isNaN(target.getTime())) return fireAt;
  const locale = lang.startsWith('zh') ? 'zh-CN' : 'en-US';
  const safeZone = (() => {
    try {
      new Intl.DateTimeFormat(locale, { timeZone }).format(target);
      return timeZone;
    } catch {
      return undefined;
    }
  })();
  const dayKey = (date: Date) =>
    new Intl.DateTimeFormat('en-CA', { timeZone: safeZone, year: 'numeric', month: '2-digit', day: '2-digit' }).format(date);
  const timeText = new Intl.DateTimeFormat(locale, {
    timeZone: safeZone,
    hour: '2-digit',
    minute: '2-digit',
    hour12: false,
  }).format(target);
  const now = new Date();
  const tomorrow = new Date(now.getTime() + 86_400_000);
  const targetDay = dayKey(target);
  if (targetDay === dayKey(now)) return `${todayLabel} ${timeText}`;
  if (targetDay === dayKey(tomorrow)) return `${tomorrowLabel} ${timeText}`;
  const dateText = new Intl.DateTimeFormat(locale, {
    timeZone: safeZone,
    month: 'numeric',
    day: 'numeric',
  }).format(target);
  return `${dateText} ${timeText}`;
}

/** A pending iPhone alarm/reminder creation request, drawn in the same row grammar as Vault requests. */
const DeviceScheduleRequestRow: React.FC<{
  request: PendingDeviceRequest;
  currentDeviceId?: string | null;
  onOpened?: () => void;
  onNotPending?: (requestId: string) => void;
}> = ({ request: r, currentDeviceId, onOpened, onNotPending }) => {
  const { t, i18n } = useTranslation();
  const { showToast } = useToast();
  const [opening, setOpening] = useState(false);
  const isAlarm = r.kind === 'alarm';
  const Icon = isAlarm ? AlarmClock : CheckSquare;
  const canOpenNatively =
    hasNativeCapability('deviceOpenRequest', 1)
    && Boolean(currentDeviceId && currentDeviceId === r.device_id);
  const whenText = formatPendingScheduleTime(
    r.fire_at,
    r.time_zone,
    i18n?.language ?? 'en',
    t('vaults.requests.deviceToday'),
    t('vaults.requests.deviceTomorrow'),
  );
  const session = r.session
    ? {
        id: r.session.id,
        label: r.session.title?.trim() || r.session.label?.trim() || r.session.id,
        isWorkbench: Boolean(r.session.is_workbench),
        isIdFallback: !r.session.title?.trim() && (!r.session.label?.trim() || r.session.label.trim() === r.session.id),
      }
    : null;

  const handleConfirm = async () => {
    if (opening) return;
    const toastKey = `device-open-request:${r.id}`;
    if (!canOpenNatively) {
      showToast(t('vaults.requests.deviceOpenUnavailable', { device: r.device_name }), 'warning', undefined, {
        replaceKey: toastKey,
      });
      return;
    }
    setOpening(true);
    try {
      const result = await nativeDeviceOpenRequest(r.id);
      if (result?.opened) {
        onOpened?.();
      } else if (result?.reason === 'not_pending') {
        showToast(t('vaults.requests.deviceOpenNotPending'), 'warning', undefined, { replaceKey: toastKey });
        if (onNotPending) {
          onNotPending(r.id);
        } else {
          onOpened?.();
        }
      } else {
        showToast(t('vaults.requests.deviceOpenRetry'), 'warning', undefined, { replaceKey: toastKey });
      }
    } finally {
      setOpening(false);
    }
  };

  return (
    <div className="flex flex-col gap-2 rounded-xl border border-gold/40 bg-gold/[0.06] px-3.5 py-2.5 sm:flex-row sm:items-center sm:gap-3.5 sm:px-4 sm:py-3">
      <div className="flex min-w-0 flex-1 items-start gap-3 sm:items-center sm:gap-3.5">
        <div
          className={cn(
            'flex size-9 shrink-0 items-center justify-center rounded-lg',
            isAlarm ? 'bg-gold/10 text-gold-ink' : 'bg-cyan/15 text-cyan-ink',
          )}
        >
          <Icon className="size-4" />
        </div>
        <div className="flex min-w-0 flex-1 flex-col gap-1">
          <div className="flex flex-wrap items-center gap-x-2 gap-y-1">
            <span className="min-w-0 truncate text-sm font-semibold text-foreground">{r.title}</span>
            <Badge variant="info">
              {isAlarm ? t('vaults.requests.deviceAlarm') : t('vaults.requests.deviceReminder')}
            </Badge>
          </div>
          <span className="flex min-w-0 items-center gap-1.5 text-xs text-muted">
            <Clock className="size-3 shrink-0" />
            <span className="shrink-0 tabular-nums">{whenText}</span>
            {session ? (
              <>
                <span aria-hidden className="size-[3px] shrink-0 rounded-full bg-current" />
                <VaultRequestSessionLink session={session} />
              </>
            ) : null}
          </span>
        </div>
      </div>
      <div
        className={cn(
          'flex shrink-0 items-center pl-12 sm:ml-auto sm:justify-end sm:pl-0',
          canOpenNatively ? 'justify-end' : 'justify-start',
        )}
      >
        {canOpenNatively ? (
          <Button size="sm" disabled={opening} onClick={() => { void handleConfirm(); }}>
            {t('vaults.requests.deviceConfirm')}
          </Button>
        ) : (
          <span className="text-xs font-medium text-muted">
            {t('vaults.requests.deviceConfirmOn', { device: r.device_name })}
          </span>
        )}
      </div>
    </div>
  );
};

/**
 * The pending requests agents are waiting on, as the Vaults page and the Inbox list them: a header,
 * one row per request, and the dialogs its Review opens (the one approval dialog, or the secret
 * dialog for a request to provide a value). The caller owns the list; `onSettled` tells it a request
 * was answered so it can drop that row and read the list again.
 */
type PendingRequestsProps = {
  /** Which page hosts this section: sets the default fold state and its separate storage key. */
  surface: VaultPendingRequestsSurface;
  requests: VaultRequest[];
  deviceRequests?: PendingDeviceRequest[];
  /** Linked device_id of the current iPhone; native open button is shown only for matching requests. */
  currentDeviceId?: string | null;
  onSettled: (requestId: string) => void;
  onDeviceRequestOpened?: () => void;
  onDeviceRequestNotPending?: (requestId: string) => void;
  /** A request to open on arrival, read in full by its id (an IM link or the desktop app's hand-off). */
  focusRequestId?: string | null;
  /** Open a focused provision request on the Protected tier (the desktop app's handoff). */
  focusStartProtected?: boolean;
  onFocusRequestOpened?: () => void;
  className?: string;
};

type OpenDialogs = {
  reviewing: VaultRequest | null;
  setReviewing: (request: VaultRequest | null) => void;
  provisioning: VaultRequest | null;
  setProvisioning: (request: VaultRequest | null) => void;
  provisionStartsProtected: boolean;
  setProvisionStartsProtected: (value: boolean) => void;
};

export const VaultPendingRequests: React.FC<PendingRequestsProps> = (props) => {
  // The open dialog is held here, above the list: a dialog outlives the row it was opened from, as
  // the request it answers leaves the list while it finishes (a wallet's done screen, a retry).
  // The fold hook also lives here so an Inbox first-visit baseline survives an empty-list gap.
  const [reviewing, setReviewing] = useState<VaultRequest | null>(null);
  const [provisioning, setProvisioning] = useState<VaultRequest | null>(null);
  const [provisionStartsProtected, setProvisionStartsProtected] = useState(false);
  const deviceRequests = props.deviceRequests ?? [];
  const allRequestKeys = useMemo(
    () => [...deviceRequests, ...props.requests],
    [deviceRequests, props.requests],
  );
  const [expanded, toggleExpanded] = useVaultPendingRequestsOpen(props.surface, allRequestKeys);
  // Nothing listed, open or to open: no section.
  if (props.requests.length === 0 && deviceRequests.length === 0 && !reviewing && !provisioning && !props.focusRequestId) return null;
  return (
    <PendingRequestsBody
      {...props}
      deviceRequests={deviceRequests}
      expanded={expanded}
      onToggleExpanded={toggleExpanded}
      open={{ reviewing, setReviewing, provisioning, setProvisioning, provisionStartsProtected, setProvisionStartsProtected }}
    />
  );
};

const PendingRequestsBody: React.FC<PendingRequestsProps & {
  deviceRequests: PendingDeviceRequest[];
  expanded: boolean;
  onToggleExpanded: () => void;
  open: OpenDialogs;
}> = ({
  requests, deviceRequests, currentDeviceId = null, onSettled, onDeviceRequestOpened, onDeviceRequestNotPending, focusRequestId, focusStartProtected = false, onFocusRequestOpened, className, expanded, onToggleExpanded, open,
}) => {
  const { t } = useTranslation();
  const api = useApi();
  const { showToast } = useToast();
  const listId = useId();
  const { reviewing, setReviewing, provisioning, setProvisioning, provisionStartsProtected, setProvisionStartsProtected } = open;

  useEffect(() => {
    if (requests.some((r) => vaultRequestReviewType(r) === 'provision') || focusRequestId) {
      void LazyVaultSecretDialog.preload().catch(() => undefined);
    }
    if (requests.some((r) => vaultRequestReviewType(r) !== 'provision') || focusRequestId) {
      void LazyVaultApprovalDialog.preload().catch(() => undefined);
    }
  }, [requests, focusRequestId]);

  const openRequest = useCallback((request: VaultRequest, startProtected = false) => {
    if (vaultRequestReviewType(request) === 'provision') {
      LazyVaultSecretDialog.reset();
      setProvisioning(request);
      setProvisionStartsProtected(isTemporaryVaultRequest(request) ? false : startProtected);
    } else {
      LazyVaultApprovalDialog.reset();
      setReviewing(request);
    }
  }, [setProvisioning, setProvisionStartsProtected, setReviewing]);

  // A focused or handed-off request is read in full by its id (rev0.4 §4.3), whether or not any
  // list has it yet; the full request decides which dialog opens.
  useEffect(() => {
    if (!focusRequestId) return undefined;
    const controller = new AbortController();
    void readFullVaultRequest(api, focusRequestId, controller.signal).then(async (read) => {
      if (controller.signal.aborted) return;
      if (read.phase === 'ready') {
        const isProvision = vaultRequestReviewType(read.request) === 'provision';
        try {
          await (isProvision ? LazyVaultSecretDialog.preload() : LazyVaultApprovalDialog.preload());
        } catch (err) {
          (isProvision ? LazyVaultSecretDialog : LazyVaultApprovalDialog).reset();
          if (controller.signal.aborted) return;
          // Keep the hand-off unconsumed so a reload tries again.
          showToast(t(isChunkLoadError(err) ? 'errorBoundary.chunkLoadBody' : 'errorBoundary.body'), 'error');
          return;
        }
        if (controller.signal.aborted) return;
        openRequest(read.request, focusStartProtected);
        onFocusRequestOpened?.();
      } else if (read.code === 'request_not_pending' || read.code === 'request_not_found') {
        // Settled or gone: say so and let the hand-off go.
        showToast(t('vaults.approval.errors.loadFailed'), 'warning');
        onFocusRequestOpened?.();
      } else {
        // Could not read it now: the hand-off stays, so a reload tries again.
        showToast(t('vaults.requests.loadFullFailed'), 'warning');
      }
    });
    return () => controller.abort();
  }, [api, focusRequestId, focusStartProtected, onFocusRequestOpened, openRequest, showToast, t]);

  // The open dialog outlives its row, so a request answered on another device, withdrawn or expired
  // leaves the list and the dialog has to be told. A list may be cut short: the request itself says.
  const [endedId, setEndedId] = useState<string | null>(null);
  useEffect(() => {
    if (!reviewing || requests.some((r) => r.id === reviewing.id)) return undefined;
    const controller = new AbortController();
    void readFullVaultRequest(api, reviewing.id, controller.signal).then((read) => {
      if (controller.signal.aborted || read.phase !== 'failed') return;
      if (read.code === 'request_not_pending' || read.code === 'request_not_found') setEndedId(reviewing.id);
    });
    return () => controller.abort();
  }, [api, requests, reviewing]);

  const handleOutcome = useCallback(
    (outcome: ApprovalOutcome) => {
      const key =
        outcome.kind === 'denied'
          ? 'vaults.requests.denied'
          : outcome.requestType === 'delete'
            ? 'vaults.deleted'
            : outcome.requestType === 'sign'
            ? 'vaults.requests.signed'
            : 'vaults.requests.approved';
      showToast(
        outcome.requestType === 'delete' && reviewing?.secret_name
          ? t(key, { name: reviewing.secret_name })
          : t(key),
        outcome.kind === 'denied' ? 'warning' : 'success',
      );
      setReviewing(null);
      if (reviewing) onSettled(reviewing.id);
    },
    [reviewing, setReviewing, showToast, t, onSettled],
  );

  const denyProvisionRequest = useCallback(
    async (request: VaultRequest) => {
      try {
        const result = await api.denyVaultRequest(request.id);
        if (!result?.ok) return false;
        setProvisioning(null);
        showToast(t('vaults.requests.denied'), 'warning');
        onSettled(request.id);
        return true;
      } catch (err: unknown) {
        showToast(vaultErrorMessage(t, err, err instanceof Error ? err.message : String(err)), 'warning');
        return false;
      }
    },
    [api, setProvisioning, showToast, t, onSettled],
  );

  const totalCount = deviceRequests.length + requests.length;

  return (
    <div className={cn('flex flex-col gap-2', className)}>
      {totalCount > 0 ? (
        <button
          type="button"
          aria-expanded={expanded}
          aria-controls={expanded ? listId : undefined}
          aria-label={t(expanded ? 'vaults.requests.collapse' : 'vaults.requests.expand', { count: totalCount })}
          onClick={onToggleExpanded}
          className="group flex min-h-9 w-full cursor-pointer items-center gap-2 rounded-lg px-1 py-1.5 text-left transition-colors hover:bg-wash active:bg-wash-press focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
        >
          <Inbox className="size-4 shrink-0 text-gold-ink" aria-hidden="true" />
          <span className="text-sm font-semibold text-foreground">{t('vaults.requests.title')}</span>
          <Badge variant="warning">{totalCount}</Badge>
          <span className="hidden min-w-0 truncate text-xs text-muted sm:inline">{t('vaults.requests.subtitle')}</span>
          <ChevronDown
            className={cn(
              'ml-auto size-4 shrink-0 text-muted transition-transform group-hover:text-foreground',
              expanded && 'rotate-180',
            )}
            aria-hidden="true"
          />
        </button>
      ) : null}
      {expanded && totalCount > 0 ? (
        <div id={listId} className="flex flex-col gap-2">
          {deviceRequests.map((r) => (
            <DeviceScheduleRequestRow
              key={r.id}
              request={r}
              currentDeviceId={currentDeviceId}
              onOpened={onDeviceRequestOpened}
              onNotPending={onDeviceRequestNotPending}
            />
          ))}
          {requests.map((r) => (
            <RequestRow key={r.id} request={r} onReview={(request) => openRequest(request)} />
          ))}
        </div>
      ) : null}
      <VaultApprovalDialogHost request={reviewing} ended={reviewing != null && endedId === reviewing.id} onResolved={handleOutcome} onClose={() => setReviewing(null)} />
      {provisioning != null ? (
        <LazyDialog onFailed={() => setProvisioning(null)}>
          <LazyVaultSecretDialog
            open
            onOpenChange={(o) => {
              if (!o) setProvisioning(null);
            }}
            request={provisioning}
            startProtected={provisionStartsProtected}
            onCancel={() => setProvisioning(null)}
            cancelLabel={t('vaults.approval.close')}
            onDeny={() => denyProvisionRequest(provisioning)}
            onCreated={(name, reason) => {
              setProvisioning(null);
              if (reason !== 'already_exists') {
                showToast(t('vaults.created', { name }), 'success');
              }
              onSettled(provisioning.id);
            }}
          />
        </LazyDialog>
      ) : null}
    </div>
  );
};
