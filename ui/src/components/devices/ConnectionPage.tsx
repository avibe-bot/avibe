// Settings · Devices · 连接方式, wired: the connection settings, the domain and its rename, and
// binding remote access again. Every change is sent once and its result is read from the
// instance's own state: a lost answer is unknown, never a failure, and never sent again. Routes:
// `/settings/remote-access/connection` and `…/connection/address` (the rename, reopenable).
import { memo, useCallback, useEffect, useMemo, useRef, useState, useSyncExternalStore } from 'react';
import { useTranslation } from 'react-i18next';
import { useLocation, useNavigate } from 'react-router-dom';

import { cleanDomainName } from '@/components/domainName';
import { isTransientUnavailable } from '@/components/workbench/letters/lettersWire';
import { defaultPartnerMailboxClient, hasAnyOpenMailbox } from '@/components/workbench/letters/partnerMailboxApi';
import type { RemoteAccessStatus, TunnelConnectivityDiagnostics, TunnelNetworkInterface } from '@/context/ApiContext';
import { useInstanceAuthorization } from '@/context/InstanceAuthorizationContext';
import { hasDesktopClient } from '@/desktop/bridge';
import { withApiDeadline } from '@/lib/apiFetch';
import { pageVia as readPageVia, subscribePageVia } from '@/lib/liveStreamVia';
import { nativeDirectAvailable, nativeDirectPathReported } from '@/lib/native';
import {
  nativeDirectChoiceAvailable, nativeDirectChoiceShell, nativeDirectOnlyAvailable, onNativeDirectChoiceChanged,
  readNativeDirectChoice, setNativeDirectChoice,
  type NativeDirectChoice,
} from '@/lib/nativeDirectChoice';
import { onPageReactivated } from '@/lib/pageActivity';
import { openLinkInNewContext } from '@/lib/pwaNavigation';
import { reportRemoteAuthorizationState } from '@/lib/remoteAuth';
import { useLatestRef } from '@/lib/useLatestRef';
import { measureNativeDirect, nativeDirectMeasureAvailable, type DirectMeasurement } from '@/lib/nativeDirectMeasure';
import { deviceUsing, directCertificateDate } from '@/lib/remoteAccessDirect';
import { useNativeDirectPath } from '../remoteAccess/useNativeDirectPath';
import { DevicesApiError, LostAnswer, devicesApi as api, type RenamePreview, type ResetAction } from './api';
import { clearClaimMarker, returnRefusal } from './claimFlow';
import { ConnectionPageView, type ConnectionPageViewProps } from './ConnectionPageView';
import { computeConnectionTimeDisplayKey, keepIfEqual, useStableOptimizeState } from './devicesPerf';
import { CONNECTION_ADDRESS_PATH, CONNECTION_PATH, CONNECTION_REBIND_HASH, DEVICES_PATH, HEALTH_RECONNECT_AFTER_SIGN_IN, NAME_WITH_ORIGINAL_ACCOUNT } from './paths';
import { renameDevices } from './rules';
import type {
  AddressState, ConnectionSetting, ConnectionState, Device, DirectPreference, RebindDialog, RebindRefusal, RebindState,
  RenameDevice, RenameRefusal, RenameStep, RetiredName, SwitchRefusal, SwitchSetting, TunnelChange, TunnelSetting,
  TunnelStatus, UnbindConfirmState, UnbindState,
} from './types';
import { deviceName } from './format';
import type { UnbindReport } from './wire';
import { useClaimFlow, type ClaimEnd } from './useClaimFlow';
import { useDamagedSignIn } from './useDamagedSignIn';
import { useNow } from './useNow';
import { useOptimizeRoute } from './useOptimizeRoute';
import { connectorConfirmedStopped, rebindRefusal, rebindUnavailable, renameRefusal, tunnelFromStatus } from './wire';

/** Why a switch did not change, as the page says it. Why the relay cannot be turned on is the
 *  state's own line after the next read, so those are not said twice. */
function switchRefusal(code: string): SwitchRefusal['reason'] | null {
  if (code === 'direct_permission_required' || code === 'relay_transport_unavailable' || code === 'relay_not_enrolled') return null;
  return code === 'tunnel_unhealthy' || code === 'connection_change_busy' ? code : 'unknown';
}

/** Why unbinding did not begin. An Agent cannot take a binding away, nor can a window that it opened. */
const unbindFailure = (error: unknown) =>
  (error instanceof DevicesApiError && error.code === 'agent_opened_this' ? 'agentOpened' as const : 'failed' as const);

const REFRESH_MS = 30_000;
/** A running unbinding is read again this often. */
const FOLLOW_UNBIND_MS = 3_000;
const FOLLOW_MS = 2_000;
/** The second question's button waits this long: a rename cannot be undone. */
const RENAME_CONFIRM_WAIT = 5;
/** Bounded wait for the optional open-mailbox check so unbinding is never stalled. */
const MAILBOX_CHECK_DEADLINE_MS = 3_000;
/** Reads without a trace of a change whose answer was lost, before the page says so. */
const LOST_CHANGE_READS = 3;
const TUNNEL_SETTINGS: readonly ConnectionSetting[] = ['protocol', 'ipFamily', 'outbound'];
const isTunnelSetting = (setting: ConnectionSetting): setting is TunnelSetting => TUNNEL_SETTINGS.includes(setting);
const RUNNING = new Set(['applying', 'verifying', 'restoring', 'unknown']);

const storedValue = (connection: ConnectionState, setting: TunnelSetting): string => (
  setting === 'protocol' ? connection.settings.transport_protocol
    : setting === 'ipFamily' ? connection.settings.edge_ip_version : connection.settings.edge_bind_address
);

const preferenceOf = (choice: NativeDirectChoice): DirectPreference => ({
  mode: choice.mode,
  reverted: choice.reverted === null ? null : { at: new Date(choice.reverted.at).toISOString(), reason: 'unreachable', from: choice.reverted.from },
  pendingRelaunch: choice.pendingRelaunch || undefined,
});

type Preview = RenamePreview & { name: string };
const MemoConnectionPageView = memo(
  function MemoConnectionPageView({
    timeDisplayKey: _timeDisplayKey,
    ...props
  }: ConnectionPageViewProps & { timeDisplayKey: string }) {
    void _timeDisplayKey;
    return <ConnectionPageView {...props} />;
  },
  (prev, next) => {
    const keys = Object.keys(next) as Array<keyof typeof next>;
    if (keys.length !== Object.keys(prev).length) return false;
    for (const key of keys) {
      // Raw `now` ticks are gated by `timeDisplayKey` (local midnight + past-due releaseAt crossings).
      if (key === 'now') continue;
      if (!Object.is(prev[key], next[key])) return false;
    }
    return true;
  },
);

export function ConnectionPage() {
  const { t, i18n } = useTranslation();
  const navigate = useNavigate();
  const location = useLocation();
  const { remote, readerPrincipal, instanceKind, capabilities, letters } = useInstanceAuthorization();
  // True only when opened directly on loopback on the computer running Avibe (excludes LAN and remote).
  const onHostComputer = readerPrincipal === 'local';
  // Connection and direct switches are Member-managed; address, unbinding, rebinding and host LAN stay the owner's.
  const canManage = capabilities.can_manage_instance;
  const owner = capabilities.is_instance_owner;
  const organization = instanceKind === 'organization';
  const lettersEnabledRef = useLatestRef(letters === true && owner);
  const unbindAbort = useRef<AbortController | null>(null);
  const asNewAbort = useRef<AbortController | null>(null);
  const alive = useRef(true);
  const go = useCallback((to: string, replace = false) => navigate(to, { state: location.state, replace }), [location.state, navigate]);

  const readHasOpenMailbox = useCallback(async (signal?: AbortSignal): Promise<boolean> => {
    if (!lettersEnabledRef.current) return false;
    try {
      const snapshot = await withApiDeadline(
        MAILBOX_CHECK_DEADLINE_MS,
        signal,
        (reqSignal) => defaultPartnerMailboxClient.listMailboxes(reqSignal),
      );
      // Unknown (`later` or missing reason) is not "none": show the warning line rather than hide it.
      if (isTransientUnavailable(snapshot.available, snapshot.reason)) return true;
      return hasAnyOpenMailbox(snapshot);
    } catch {
      return true;
    }
  }, [lettersEnabledRef]);

  // ── the connection settings ──
  const [load, setLoad] = useState<'loading' | 'ready' | 'unavailable'>('loading');
  const [connection, setConnection] = useState<ConnectionState | null>(null);
  const [status, setStatus] = useState<RemoteAccessStatus | null>(null);
  // Freshness is judged against a clock that moves: a status that can no longer be read again
  // must grow too old to speak for now.
  const now = useNow();
  /** Reads still owed after a switch whose answer was lost: the state says what became of it. */
  const [settling, setSettling] = useState(0);
  const [localChange, setLocalChange] = useState<TunnelChange | undefined>();
  const [refused, setRefused] = useState<SwitchRefusal | undefined>();
  const [sending, setSending] = useState<ConnectionSetting | undefined>();
  const [diagnosticsOpen, setDiagnosticsOpen] = useState(false);
  // 「测速」: this device's shell measures; the result lives only in this page.
  const [measurement, setMeasurement] = useState<{ running?: boolean; result?: DirectMeasurement; error?: 'busy' | 'failed' }>({});
  const [diagnostics, setDiagnostics] = useState<TunnelConnectivityDiagnostics | null>(null);
  const [diagnosing, setDiagnosing] = useState(false);
  const [diagnosticsError, setDiagnosticsError] = useState<string | undefined>();
  const interfaces = useRef<TunnelNetworkInterface[]>([]);
  /** A change of direct or the relay the instance accepted and had not written yet: whose it is. */
  const awaited = useRef<{ row: SwitchSetting; id: string } | null>(null);
  /** A tunnel change whose answer never arrived: what was asked, and how often the state was read since. */
  const lostSetting = useRef<{ setting: TunnelSetting; to: string; reads: number } | null>(null);

  const readConnection = useCallback(async () => {
    try {
      if (interfaces.current.length === 0) interfaces.current = await api.interfaces().catch(() => []);
      const next = await api.connection(interfaces.current);
      if (!alive.current) return;
      if (next) {
        setConnection((prev) => keepIfEqual(prev, next));
        setLoad('ready');
        setSettling((left) => Math.max(0, left - 1));
        const waited = awaited.current;
        if (waited && next.switching?.id !== waited.id) {
          // The switch this page asked for is no longer on its way: the instance's record of that
          // same change says whether it was written. A refusal after acceptance is said like one before.
          awaited.current = null;
          const ended = next.switched;
          if (ended?.id === waited.id && ended.failed) {
            const reason = switchRefusal(ended.reason);
            if (reason) setRefused({ row: waited.row, reason });
          }
        }
        const lost = lostSetting.current;
        if (!lost) {
          // The instance's own word replaces what this page assumed while it waited.
          setLocalChange((current) => (current && current.state !== 'failed' ? undefined : current));
        } else if (next.change?.setting === lost.setting && (next.change.to === undefined || next.change.to === lost.to)) {
          // The change whose answer was lost is the one the instance reports: its word, not ours.
          lostSetting.current = null;
          setLocalChange(undefined);
        } else if (storedValue(next, lost.setting) === lost.to) {
          lostSetting.current = null;
          setLocalChange(undefined);
        } else {
          // No trace of it yet. A few reads decide that it never arrived; until then it is unknown.
          lost.reads += 1;
          if (lost.reads >= LOST_CHANGE_READS) {
            lostSetting.current = null;
            setLocalChange({ setting: lost.setting, state: 'failed', from: storedValue(next, lost.setting), reason: 'unknown' });
          }
        }
      } else {
        setLoad('unavailable');
      }
    } catch (error) {
      if (!alive.current) return;
      // A lost answer says nothing: what is on the page stays, and the next read decides.
      if (error instanceof LostAnswer) setLoad((current) => (current === 'loading' ? 'unavailable' : current));
      else setLoad('unavailable');
    }
  }, []);

  const readStatus = useCallback(async () => {
    try {
      const next = await api.status();
      if (alive.current && typeof next.paired === 'boolean') setStatus((prev) => keepIfEqual(prev, next));
    } catch {
      // The last status stays; its age is what the page shows it by.
    }
  }, []);

  // ── the domain, and binding again ──
  const [address, setAddress] = useState<AddressState | null>(null);
  const [devices, setDevices] = useState<Device[]>([]);
  // 「解除绑定」: what the instance reports, the confirmation open, and a press this page made whose
  // report has not been read yet.
  const [unbindReport, setUnbindReport] = useState<UnbindReport | undefined>();
  const [unbindConfirm, setUnbindConfirm] = useState<UnbindConfirmState | undefined>();
  const [unbindOpening, setUnbindOpening] = useState(false);
  const [unbindPressed, setUnbindPressed] = useState(false);
  const [unbindFailed, setUnbindFailed] = useState<false | 'failed' | 'agentOpened'>(false);
  const unbindConfirmation = useRef<string | null>(null);
  /** Which press of this page (unbinding, or binding as new deleting first) has no report read
   *  since. An unbinding the instance accepted is reported at once, so a read begun after the press
   *  that reports none means nothing began (a request lost before it arrived). */
  const unbindPressedAt = useRef<number | null>(null);
  const unbindPresses = useRef(0);
  /** This page started the unbinding it follows: its end takes the page on to the Devices page.
   *  `followed` re-runs that check when following begins, for an end already read before it. */
  const followingUnbind = useRef(false);
  /** The unbinding followed is binding as a new computer whose Avibe was another account's: the
   *  Devices page then says the name stays with the original account, not "your account". */
  const otherAccountsName = useRef(false);
  const [followed, setFollowed] = useState(0);
  /** Device reads in the order they began, and the latest one applied: an older answer arriving
   *  after a newer one (a read begun before the press, answered after it) is set aside. */
  const deviceReads = useRef(0);
  const deviceReadApplied = useRef(0);
  const readDevices = useCallback(async () => {
    const startedAt = unbindPresses.current;
    const order = ++deviceReads.current;
    try {
      const snapshot = await api.devices();
      if (!alive.current || order < deviceReadApplied.current) return;
      deviceReadApplied.current = order;
      setDevices((prev) => keepIfEqual(prev, snapshot.devices));
      setUnbindReport((prev) => keepIfEqual(prev, snapshot.unbind));
      const pressedAt = unbindPressedAt.current;
      if (snapshot.unbind || (pressedAt !== null && startedAt >= pressedAt)) {
        unbindPressedAt.current = null;
        setUnbindPressed(false);
        // Pressed, and the instance reports nothing: nothing began. Said, never silent.
        if (!snapshot.unbind && pressedAt !== null) {
          followingUnbind.current = false;
          setUnbindFailed('failed');
        }
      }
    } catch {
      // The list stays as it was read last.
    }
  }, []);
  const markUnbindPressed = useCallback(() => {
    unbindPresses.current += 1;
    unbindPressedAt.current = unbindPresses.current;
    followingUnbind.current = true;
    setFollowed((count) => count + 1);
    setUnbindPressed(true);
  }, []);
  const [step, setStep] = useState<RenameStep | undefined>();
  const preview = useRef<Preview | null>(null);
  const lostChange = useRef<{ reads: number } | null>(null);
  const renameFrom = useRef<string | null>(null);
  /** The dialog of a running change was closed: its end is not brought back as a dialog. */
  const renameDismissed = useRef(false);
  /** Which request of the rename dialog is the current one. The page outlives the dialog, so an
   *  answer is acted on as the dialog's only while nothing has closed it or changed the name
   *  since the request was sent. */
  const renameRun = useRef(0);
  /** The address a change this page sent is heading for, until the page has seen how it ended. */
  const [tracking, setTracking] = useState<{ hostname: string; isReturn?: boolean } | null>(null);
  const [rebind, setRebind] = useState<RebindState | undefined>();
  const rebindRef = useRef<RebindState | undefined>(undefined);
  // A bind-again whose return from avibe.bot was refused lands here with the callback's one
  // allowlisted word (the Devices page hands it on): read once, said, and removed.
  const [returned] = useState(() => returnRefusal(location.search));
  const [rebindRefused, setRebindRefused] = useState<RebindRefusal | undefined>(() => (returned ? rebindRefusal(returned) : undefined));
  useEffect(() => {
    const params = new URLSearchParams(location.search);
    if (!params.has('claim_error')) return;
    params.delete('claim_error');
    const search = params.toString();
    navigate({ pathname: location.pathname, search: search ? `?${search}` : '', hash: location.hash }, { replace: true, state: location.state });
  }, [location.hash, location.pathname, location.search, location.state, navigate]);
  const [rebindDialog, setRebindDialog] = useState<RebindDialog | undefined>();
  const [rebindBusy, setRebindBusy] = useState(false);
  const resetConfirmation = useRef<string | null>(null);

  const readAddress = useCallback(async (): Promise<AddressState | null> => {
    try {
      const next = await api.address();
      if (alive.current) setAddress((prev) => keepIfEqual(prev, next));
      return next;
    } catch {
      return null;
    }
  }, []);

  // The row exists only on the overview's own word. A build without binding again answers 404:
  // no row, and nothing said about it. Anything that is not that word (no answer, something that
  // is not its JSON, the tunnel's own error, the role gate) leaves what was known before.
  const readRebind = useCallback(async (): Promise<RebindState | undefined> => {
    let next: RebindState | undefined;
    try {
      next = await api.rebind();
    } catch (error) {
      if (!(error instanceof DevicesApiError)) return rebindRef.current;
      if (error.status === 404) next = undefined;
      else {
        const said = rebindUnavailable(error.code);
        if (!said) return rebindRef.current;
        next = said;
      }
    }
    // Anywhere but this computer the instance refuses the overview: said as where it is done.
    if (next && remote) next = { state: 'remote' };
    rebindRef.current = next;
    if (alive.current) setRebind((prev) => keepIfEqual(prev, next));
    return next;
  }, [remote]);

  const onRebindEnd = useCallback((end: ClaimEnd) => {
    void (async () => {
      const [next] = await Promise.all([readRebind(), readAddress(), readStatus()]);
      if (!alive.current) return;
      if (end.state === 'bound') {
        clearClaimMarker();
        setRebindRefused(undefined);
        setRebindDialog({ kind: 'bound', disposition: end.claim.disposition ?? 'unknown', host: end.claim.hostname });
        return;
      }
      // Only its starter may confirm a reset: the marker stays while that is offered.
      if (next?.state !== 'asNewOffered') clearClaimMarker();
      // A claim this instance no longer knows says nothing; the overview speaks for itself.
      if (end.code === 'claim_unavailable' || end.code === 'installation_unverified') setRebindRefused(undefined);
      else setRebindRefused(rebindRefusal(end.code === 'no_answer' ? undefined : end.code, end.seconds));
    })();
  }, [readAddress, readRebind, readStatus]);
  const flow = useClaimFlow({ kind: 'rebind', locale: i18n.language, onEnd: onRebindEnd, returned });

  // ── the shell's own path and choice (the Avibe App, a Desktop window) ──
  const pageVia = useSyncExternalStore(subscribePageVia, readPageVia, () => null);
  const nativePath = useNativeDirectPath(pageVia);
  const [preference, setPreference] = useState<DirectPreference | undefined>();
  useEffect(() => {
    if (!nativeDirectChoiceAvailable()) return undefined;
    let current = true;
    const read = () => { void readNativeDirectChoice().then((choice) => { if (current && choice) setPreference((prev) => keepIfEqual(prev, preferenceOf(choice))); }); };
    read();
    const stop = onNativeDirectChoiceChanged((choice) => setPreference((prev) => keepIfEqual(prev, preferenceOf(choice))));
    // A Desktop shell before `directPreference` 2 sends no event when its own menu changes the
    // choice: coming back to the page reads it again, and so does the page's own refresh.
    const stopReactivated = onPageReactivated(read);
    const timer = window.setInterval(() => { if (document.visibilityState === 'visible') read(); }, REFRESH_MS);
    return () => {
      current = false;
      stop();
      stopReactivated();
      window.clearInterval(timer);
    };
  }, []);

  useEffect(() => {
    if (!canManage) navigate(DEVICES_PATH, { replace: true, state: location.state });
  }, [canManage, location.state, navigate]);

  useEffect(() => {
    alive.current = true;
    if (!canManage) return () => { alive.current = false; };
    queueMicrotask(() => {
      void readConnection();
      void readStatus();
      if (owner) {
        void readAddress();
        void readRebind();
        void readDevices();
      }
    });
    const refresh = () => {
      if (document.visibilityState !== 'visible') return;
      void readConnection();
      void readStatus();
      if (owner) {
        void readRebind();
        void readAddress();
        void readDevices();
      }
    };
    const timer = window.setInterval(refresh, REFRESH_MS);
    const stop = onPageReactivated(refresh);
    return () => {
      alive.current = false;
      unbindAbort.current?.abort();
      unbindAbort.current = null;
      asNewAbort.current?.abort();
      asNewAbort.current = null;
      window.clearInterval(timer);
      stop();
    };
  }, [canManage, owner, readAddress, readConnection, readDevices, readRebind, readStatus]);

  const onStatus = useCallback((next: RemoteAccessStatus) => setStatus((prev) => keepIfEqual(prev, next)), []);
  const { optimize, recovering, run: optimizeRoute } = useOptimizeRoute({ status, now, onStatus, refresh: readStatus });
  const stableOptimize = useStableOptimizeState(optimize);

  // While a change is running (or its answer was lost), only reads: the state says how it ended.
  const change = localChange ?? connection?.change;
  const following = Boolean(change && RUNNING.has(change.state)) || Boolean(connection?.switching) || recovering || settling > 0;
  useEffect(() => {
    if (!following) return undefined;
    const timer = window.setInterval(() => { void readConnection(); void readStatus(); }, FOLLOW_MS);
    return () => window.clearInterval(timer);
  }, [following, readConnection, readStatus]);

  // A rename that avibe.bot has not answered yet is followed the same way. `renameFrom` is the
  // name it had when the change was first seen, so the list afterwards is the right name's.
  const operation = address?.operation;
  // A change this page sent and has not seen the end of is followed whether or not its dialog is
  // open: closing the dialog must not stop the page from learning that the address changed.
  const renameRunning = operation?.state === 'pending' || operation?.state === 'applying' || tracking !== null;
  const currentHost = address?.hostname;
  useEffect(() => {
    if (renameRunning && currentHost && !renameFrom.current) renameFrom.current = currentHost;
  }, [currentHost, renameRunning]);
  useEffect(() => {
    if (!renameRunning) return undefined;
    const timer = window.setInterval(() => {
      void readAddress().then((next) => {
        if (!alive.current || !next) return;
        if (next.operation?.state === 'pending' || next.operation?.state === 'applying') return;
        const lost = lostChange.current;
        const previous = renameFrom.current;
        const changed = Boolean(previous) && next.hostname !== previous;
        if (lost && !changed && !next.operation) {
          // No trace of the change yet: a few reads decide that it never arrived.
          lost.reads += 1;
          if (lost.reads < LOST_CHANGE_READS) return;
        }
        lostChange.current = null;
        renameFrom.current = null;
        setTracking(null);
        const name = preview.current?.name ?? '';
        const dismissed = renameDismissed.current;
        renameDismissed.current = false;
        if (dismissed && !changed) {
          // Closed while it ran: how it ended is in the domain's row, not in a dialog that returns.
          setStep(undefined);
        } else if (changed && previous) {
          setStep({ step: 'done', hostname: next.hostname, previous, retired: next.retired.find((each) => each.hostname === previous) ?? null });
        } else if (next.operation?.state === 'failed') {
          setStep({ step: 'form', name, refusal: next.operation.error ?? { code: 'unknown', raw: 'unknown' } });
        } else {
          setStep({ step: 'form', name, refusal: { code: 'unknown', raw: lost ? 'no_answer' : 'unknown' } });
        }
      });
    }, FOLLOW_MS);
    return () => window.clearInterval(timer);
  }, [readAddress, renameRunning]);

  // The confirm button's wait.
  const countdown = step?.step === 'confirm' ? step.countdown : 0;
  useEffect(() => {
    if (countdown <= 0) return undefined;
    const timer = window.setTimeout(() => {
      setStep((current) => (current?.step === 'confirm' ? { ...current, countdown: current.countdown - 1 } : current));
    }, 1000);
    return () => window.clearTimeout(timer);
  }, [countdown]);

  // A link to the bind-again row lands on it.
  const rebindShown = Boolean(rebind);
  useEffect(() => {
    if (rebindShown && location.hash === CONNECTION_REBIND_HASH) document.getElementById('rebind')?.scrollIntoView({ block: 'center' });
  }, [location.hash, rebindShown]);

  const connectionRef = useLatestRef(connection);
  const changeSetting = useCallback((setting: ConnectionSetting, to: string | boolean) => {
    const currentConnection = connectionRef.current;
    if (!currentConnection) return;
    setRefused(undefined);
    const tunnelSetting = isTunnelSetting(setting) ? setting : null;
    const from = tunnelSetting ? storedValue(currentConnection, tunnelSetting) : '';
    if (tunnelSetting) setLocalChange({ setting: tunnelSetting, state: 'applying' });
    else setSending(setting);
    void (async () => {
      try {
        const answer = await api.changeConnection(setting, to);
        if ((setting === 'direct' || setting === 'relay') && answer.operationId) awaited.current = { row: setting, id: answer.operationId };
        if (tunnelSetting && alive.current) setLocalChange(undefined);
      } catch (error) {
        if (!alive.current) return;
        if (error instanceof LostAnswer) {
          // Unknown, not failed: the result is read again, the change is never sent twice.
          if (tunnelSetting) {
            lostSetting.current = { setting: tunnelSetting, to: String(to), reads: 0 };
            setLocalChange({ setting: tunnelSetting, state: 'unknown' });
          } else {
            // A switch can drop the very connection its answer came over: read at once, and again
            // until the state has been read over whatever path is left.
            setSettling(LOST_CHANGE_READS);
          }
        } else if (tunnelSetting) {
          const busy = error instanceof DevicesApiError && error.code === 'connection_change_busy';
          setLocalChange({ setting: tunnelSetting, state: 'failed', from, reason: busy ? 'connection_change_busy' : 'unknown' });
        } else if (!isTunnelSetting(setting)) {
          const reason = switchRefusal(error instanceof DevicesApiError ? error.code : '');
          if (reason) setRefused({ row: setting, reason });
        }
      } finally {
        if (alive.current) setSending(undefined);
        await readConnection();
      }
    })();
  }, [connectionRef, readConnection]);

  const runMeasure = useCallback(() => {
    setMeasurement((current) => ({ result: current.result, running: true }));
    void measureNativeDirect().then((answer) => {
      if (!alive.current) return;
      setMeasurement((current) => (typeof answer === 'string' ? { result: current.result, error: answer } : { result: answer }));
    });
  }, []);

  const runDiagnostics = useCallback(() => {
    setDiagnosing(true);
    setDiagnosticsError(undefined);
    void (async () => {
      try {
        const result = await api.diagnose();
        if (!alive.current) return;
        if (result?.ok === false) setDiagnosticsError(t('errors.remote_access_diagnostics_failed'));
        else setDiagnostics(result);
      } catch {
        if (alive.current) setDiagnosticsError(t('errors.remote_access_diagnostics_failed'));
      } finally {
        if (alive.current) setDiagnosing(false);
      }
    })();
  }, [t]);

  // ── rename ──
  const addressOpen = location.pathname.replace(/\/+$/, '') === CONNECTION_ADDRESS_PATH;
  const rename = useMemo<RenameStep | undefined>(() => {
    if (step?.step === 'cleanup' || step?.step === 'done') return step;
    // A change that is still running is said in the domain's row at all times; its dialog is open
    // only where the person asked for it (the rename's own address, or the change they just
    // confirmed), so closing it gives the page back.
    if (operation && operation.state !== 'failed') {
      return addressOpen || step?.step === 'pending'
        ? { step: 'pending', hostname: operation.hostname, ...(operation.isReturn ? { isReturn: true } : {}) }
        : undefined;
    }
    if (step) return step;
    // Where this Avibe's name cannot be changed here there is no dialog, whatever the address says.
    if (!addressOpen || !address || !address.eligible) return undefined;
    // Reopened: a change that was refused meanwhile is said first.
    return operation?.state === 'failed'
      ? { step: 'form', name: '', refusal: operation.error ?? { code: 'unknown', raw: 'unknown' }, earlier: true }
      : { step: 'form', name: '' };
  }, [address, addressOpen, operation, step]);

  // The rename's own address on an Avibe whose name cannot be changed here is the connection page.
  const noRename = addressOpen && address !== undefined && address !== null && !address.eligible && !operation && !step;
  useEffect(() => {
    if (noRename) navigate(CONNECTION_PATH, { replace: true, state: location.state });
  }, [location.state, navigate, noRename]);

  const refusalOf = useCallback((error: unknown): RenameRefusal => (
    error instanceof DevicesApiError ? renameRefusal({ ...error.body, error: error.code }) : { code: 'unknown', raw: 'no_answer' }
  ), []);

  const renameRef = useLatestRef(rename);
  const devicesRef = useLatestRef(devices);
  const stepRef = useLatestRef(step);
  const addressRef = useLatestRef(address);
  const renameRunningRef = useLatestRef(renameRunning);
  const addressOpenRef = useLatestRef(addressOpen);
  const flowRef = useLatestRef(flow);
  const unbindReportRef = useLatestRef(unbindReport);

  const renameContinue = useCallback(() => {
    const currentRename = renameRef.current;
    if (currentRename?.step !== 'form' || !currentRename.name) return;
    const { name } = currentRename;
    renameRun.current += 1;
    const run = renameRun.current;
    const current = () => alive.current && renameRun.current === run;
    setStep({ step: 'form', name, busy: true });
    void (async () => {
      try {
        const answer = await api.previewRename(name, devicesRef.current.find((each) => each.self)?.id);
        // Closed, or another name typed, while this was on its way: it is nobody's answer now.
        if (!current()) return;
        preview.current = { ...answer, name };
        setStep({
          step: 'confirm', name, hostname: answer.hostname, countdown: RENAME_CONFIRM_WAIT, isReturn: answer.isReturn,
          releaseAt: answer.releaseAt, holdDays: answer.holdDays, healthConnected: answer.healthConnected, devices: answer.devices,
        });
      } catch (error) {
        if (current()) setStep({ step: 'form', name, refusal: refusalOf(error) });
      }
    })();
  }, [devicesRef, refusalOf, renameRef]);

  const renameConfirm = useCallback(() => {
    const pending = preview.current;
    const currentStep = stepRef.current;
    if (currentStep?.step !== 'confirm' || !pending) return;
    const previous = addressRef.current?.hostname ?? '';
    renameFrom.current = previous || null;
    renameDismissed.current = false;
    lostChange.current = null;
    renameRun.current += 1;
    const run = renameRun.current;
    // The change was sent and cannot be unsent by closing its dialog. It is followed either way;
    // only the dialog does not come back to someone who closed it, except to say the address
    // has changed.
    const follow = () => {
      setTracking({ hostname: pending.hostname, ...(pending.isReturn ? { isReturn: true } : {}) });
      if (renameRun.current === run) setStep({ step: 'pending', hostname: pending.hostname, ...(pending.isReturn ? { isReturn: true } : {}) });
      else renameDismissed.current = true;
    };
    setStep({ ...currentStep, busy: true });
    void (async () => {
      try {
        const answer = await api.changeAddress(pending.confirmationId);
        const next = await readAddress();
        if (!alive.current) return;
        if (answer.state === 'applied') {
          renameFrom.current = null;
          setStep({ step: 'done', hostname: answer.hostname, previous, retired: next?.retired.find((each) => each.hostname === previous) ?? null });
        } else follow();
      } catch (error) {
        if (!alive.current) return;
        if (error instanceof LostAnswer) {
          // Unknown: the address state says whether the change is running, done, or never arrived.
          lostChange.current = { reads: 0 };
          follow();
          return;
        }
        renameFrom.current = null;
        await readAddress();
        if (alive.current && renameRun.current === run) setStep({ step: 'form', name: pending.name, refusal: refusalOf(error) });
      }
    })();
  }, [addressRef, readAddress, refusalOf, stepRef]);

  const renameClose = useCallback(() => {
    if (renameRunningRef.current) renameDismissed.current = true;
    renameRun.current += 1;
    setStep(undefined);
    preview.current = null;
    if (addressOpenRef.current) go(CONNECTION_PATH, true);
  }, [addressOpenRef, go, renameRunningRef]);

  const damagedCanSignIn = !remote && owner && rebind?.state === 'damaged' && rebind.canSignIn === true;
  const handleDamagedSignInBound = useCallback((healthReconnect: boolean) => {
    reportRemoteAuthorizationState('changed');
    navigate(DEVICES_PATH, {
      replace: true,
      state: {
        ...(location.state as Record<string, unknown> | null),
        [HEALTH_RECONNECT_AFTER_SIGN_IN]: healthReconnect,
      },
    });
  }, [location.state, navigate]);
  const damagedSignIn = useDamagedSignIn({
    enabled: damagedCanSignIn,
    initialAttempt: rebind?.state === 'damaged' ? (rebind.attempt ?? null) : null,
    locale: i18n.language,
    onBound: handleDamagedSignInBound,
  });
  const damagedSignInRef = useLatestRef(damagedSignIn);
  const handleSignInDamagedBinding = useCallback(() => { void damagedSignInRef.current.start(); }, [damagedSignInRef]);
  const handleOpenSignInAgain = useCallback(() => { damagedSignInRef.current.openAgain(); }, [damagedSignInRef]);
  const handleCancelSignIn = useCallback(() => { void damagedSignInRef.current.cancel(); }, [damagedSignInRef]);

  // ── binding again ──
  const flowBusy = flow.phase !== 'idle';
  const rebindState = useMemo<RebindState | undefined>(() => {
    if (!rebind) return undefined;
    if (rebind.state === 'ready') return { ...rebind, busy: flowBusy, refusal: rebindRefused ?? rebind.refusal, ...(organization ? { organization: true } : {}) };
    if (rebind.state === 'asNewOffered') return { ...rebind, busy: flowBusy || rebindBusy, refusal: rebindRefused };
    if (rebind.state === 'damaged') return { ...rebind, busy: rebindBusy, refusal: rebindRefused, ...(organization ? { organization: true } : {}) };
    if (rebind.state === 'remote' && organization) return { ...rebind, organization: true };
    return rebind;
  }, [flowBusy, organization, rebind, rebindBusy, rebindRefused]);
  const rebindStateRef = useLatestRef(rebindState);

  // Binding as a new computer deletes the binding at avibe.bot first, as unbinding does; after
  // avibe.bot refused that because this computer's key no longer works, a separate question clears
  // this computer only. When sealed binding credentials are damaged (`needs_reentry`), the local-only
  // damaged-reset route clears this computer directly with no claim attempt.
  const resetAction = useRef<ResetAction | 'damaged'>('unbind');
  const offerAsNew = useCallback(() => {
    const currentRebind = rebindStateRef.current;
    if (currentRebind?.state === 'damaged') {
      if (asNewAbort.current) return;
      setRebindBusy(true);
      setRebindRefused(undefined);
      damagedSignInRef.current.setRefusal(undefined);
      const controller = new AbortController();
      asNewAbort.current = controller;
      void (async () => {
        try {
          const [answer, hasOpenMailbox] = await Promise.all([
            api.previewDamagedReset().catch((err) => {
              controller.abort();
              throw err;
            }),
            readHasOpenMailbox(controller.signal),
          ]);
          if (!alive.current || asNewAbort.current !== controller) return;
          resetAction.current = 'damaged';
          resetConfirmation.current = answer.confirmationId;
          setRebindDialog({
            kind: 'asNewLocal',
            healthConnected: answer.hasSyncedHealthData,
            hasOpenMailbox,
            damaged: true,
            ...(currentRebind.canSignIn ? { canSignIn: true } : {}),
          });
        } catch (error) {
          if (alive.current && asNewAbort.current === controller) {
            setRebindRefused(rebindRefusal(error instanceof DevicesApiError ? error.code : undefined));
          }
          await readRebind();
        } finally {
          if (asNewAbort.current === controller) {
            asNewAbort.current = null;
            if (alive.current) setRebindBusy(false);
          }
        }
      })();
      return;
    }
    const id = flowRef.current.claimId;
    if (!id || asNewAbort.current) return;
    setRebindBusy(true);
    setRebindRefused(undefined);
    const currentReport = unbindReportRef.current;
    const refusedKey = currentReport?.state === 'notUnbound' && currentReport.reason === 'invalidCredential';
    const controller = new AbortController();
    asNewAbort.current = controller;
    void (async () => {
      try {
        const action: ResetAction = refusedKey ? 'localAfterRefusal' : 'unbind';
        const [answer, hasOpenMailbox] = await Promise.all([
          api.previewReset(id, action).catch((err) => {
            controller.abort();
            throw err;
          }),
          readHasOpenMailbox(controller.signal),
        ]);
        if (!alive.current || asNewAbort.current !== controller) return;
        resetAction.current = action;
        resetConfirmation.current = answer.confirmationId;
        const currentAddress = addressRef.current;
        setRebindDialog(action === 'unbind'
          ? { kind: 'asNewCloud', healthConnected: answer.healthConnected, hasOpenMailbox, releaseAt: currentAddress?.releaseAtIfChangedNow, holdDays: currentAddress?.holdDays }
          : { kind: 'asNewLocal', healthConnected: answer.healthConnected, hasOpenMailbox });
      } catch (error) {
        if (alive.current && asNewAbort.current === controller) {
          setRebindRefused(rebindRefusal(error instanceof DevicesApiError ? error.code : undefined));
        }
        void readRebind();
      } finally {
        if (asNewAbort.current === controller) {
          asNewAbort.current = null;
          if (alive.current) setRebindBusy(false);
        }
      }
    })();
  }, [addressRef, damagedSignInRef, flowRef, organization, readHasOpenMailbox, readRebind, rebindStateRef, unbindReportRef]);

  const confirmAsNew = useCallback(() => {
    const confirmation = resetConfirmation.current;
    const action = resetAction.current;
    const id = flowRef.current.claimId;
    if (!confirmation || (action !== 'damaged' && !id)) return;
    const oldHost = addressRef.current?.hostname;
    const currentRebind = rebindStateRef.current;
    const otherAccount = currentRebind?.state === 'asNewOffered' && currentRebind.reason === 'other_account';
    const wasOrganization = organization;
    setRebindBusy(true);
    void (async () => {
      try {
        const result = action === 'damaged'
          ? await api.damagedReset(confirmation)
          : await api.reset(id!, confirmation, action);
        resetConfirmation.current = null;
        // Deleting at avibe.bot first: the claim stays this tab's, for a refusal to be asked about.
        if (result === 'unbinding') {
          if (alive.current) {
            setRebindDialog(undefined);
            otherAccountsName.current = otherAccount;
            markUnbindPressed();
          }
          return;
        }
        clearClaimMarker();
        if (result === 'unpaired') reportRemoteAuthorizationState('changed');
        if (alive.current) {
          setRebindDialog(result === 'unpaired'
            ? { kind: 'resetDone', oldHost, ...(wasOrganization ? { organization: true } : {}) }
            : undefined);
        }
      } catch (error) {
        if (alive.current) {
          setRebindDialog(undefined);
          // A lost answer is unknown: the reads below say whether it began. Deleting first, it is
          // followed as an unbinding this page started: a read that reports none ends it, and one
          // reported unbound goes on to the Devices page.
          if (error instanceof LostAnswer) {
            if (action === 'unbind') {
              otherAccountsName.current = otherAccount;
              markUnbindPressed();
            }
          } else setRebindRefused(rebindRefusal(error instanceof DevicesApiError ? error.code : undefined));
        }
      } finally {
        if (alive.current) setRebindBusy(false);
        await Promise.all([readRebind(), readAddress(), readStatus(), readConnection(), readDevices()]);
      }
    })();
  }, [addressRef, flowRef, markUnbindPressed, organization, readAddress, readConnection, readDevices, readRebind, readStatus, rebindStateRef]);

  const rawTunnel = tunnelFromStatus(status, now);
  const bindingRejected = Boolean(rebind && 'rejected' in rebind && rebind.rejected === true);
  const connectorStopped = connectorConfirmedStopped(status);
  const tunnel = useMemo<TunnelStatus>(() => {
    if (bindingRejected && connectorStopped) return { state: 'down' };
    if (bindingRejected && !connectorStopped && !status?.running) return { state: 'unknown' };
    return { state: rawTunnel.state, ms: rawTunnel.ms, active: rawTunnel.active };
  }, [bindingRejected, connectorStopped, rawTunnel.active, rawTunnel.ms, rawTunnel.state, status?.running]);
  // Whose a device in a rename's list is, where the page can tell without guessing: against the
  // owner's own account when this session carries one or the list read before names it; else,
  // when the list holds more than one account, each row says its own.
  const ownAccount = useMemo(
    () => devices.find((each) => each.self)?.account ?? devices.find((each) => each.group === 'mine' && each.account)?.account,
    [devices],
  );
  const renameDevicesList = useMemo(() => renameDevices(devices), [devices]);
  const renameShown = useMemo<RenameStep | undefined>(() => {
    if (!rename) return undefined;
    if (rename.step !== 'cleanup' && rename.step !== 'done') return rename;
    const withPeople = (list: RenameDevice[]): RenameDevice[] => {
      const accounts = new Set(list.map((each) => each.account).filter(Boolean));
      return list.map((each) => ({
        ...each,
        person: each.account && (ownAccount ? each.account !== ownAccount : accounts.size > 1) ? each.account : undefined,
      }));
    };
    const peopled = (retired: RetiredName): RetiredName => ({ ...retired, devices: withPeople(retired.devices) });
    // The dialog names an old address; what is shown about it is the latest read, so a device that
    // reports its clean-up while the dialog is open is seen to. The copy taken when the dialog
    // opened stands in only while the address state no longer lists the name.
    const latest = (name: string, taken: RetiredName | null): RetiredName | null => (
      address?.retired.find((each) => each.hostname === name) ?? taken
    );
    if (rename.step === 'cleanup') {
      return { ...rename, retired: peopled(latest(rename.retired.hostname, rename.retired) ?? rename.retired) };
    }
    const doneList = latest(rename.previous, rename.retired);
    return { ...rename, retired: doneList ? peopled(doneList) : null };
  }, [address?.retired, ownAccount, rename]);
  const shown = useMemo(
    () => (connection ? (connection.change === change ? connection : { ...connection, change }) : null),
    [change, connection],
  );
  const addressHostname = address?.hostname;
  const statusPublicUrl = status?.public_url;
  const host = useMemo(() => {
    if (addressHostname !== undefined) return addressHostname;
    try {
      return statusPublicUrl ? new URL(statusPublicUrl).host : undefined;
    } catch {
      return undefined;
    }
  }, [addressHostname, statusPublicUrl]);

  // ── 「解除绑定」 ──
  // A running unbinding is followed until it settles.
  const unbindRunning = unbindPressed || unbindReport?.state === 'unbinding';
  // An unbinding this page started has ended at avibe.bot and here: on to the Devices page, which
  // says so and offers 「开启远程访问」 (binding as a new computer continues from there too).
  const unbound = unbindReport?.state === 'unbound';
  useEffect(() => {
    if (!unbound || !followingUnbind.current) return;
    followingUnbind.current = false;
    clearClaimMarker();
    reportRemoteAuthorizationState('changed');
    const originalAccount = otherAccountsName.current;
    otherAccountsName.current = false;
    navigate(DEVICES_PATH, {
      replace: true,
      // Always said, so an earlier run's word carried in this document's state is not reused.
      state: { ...(location.state as Record<string, unknown> | null), [NAME_WITH_ORIGINAL_ACCOUNT]: originalAccount },
    });
  }, [followed, location.state, navigate, unbound]);
  useEffect(() => {
    if (!unbindRunning) return undefined;
    const timer = window.setInterval(() => { void readDevices(); void readStatus(); void readAddress(); }, FOLLOW_UNBIND_MS);
    return () => window.clearInterval(timer);
  }, [readAddress, readDevices, readStatus, unbindRunning]);
  const unbind = useMemo<UnbindState | undefined>(() => {
    if (!owner || !host) return undefined;
    if (unbindRunning) return { state: 'unbinding' };
    if (unbindReport?.state === 'repair') return { state: 'needsRepair' };
    if (unbindReport?.state === 'notUnbound') {
      // A key that no longer works is the binding-rejected state the row below already says.
      return unbindReport.reason === 'ineligible' ? { state: 'notChanged' } : { state: 'ineligible' };
    }
    return unbindFailed
      ? { state: 'failed', ...(unbindOpening && { busy: true }), ...(unbindFailed === 'agentOpened' && { agentOpened: true }) }
      : (unbindOpening ? { state: 'ready', busy: true } : { state: 'ready' });
  }, [host, owner, unbindFailed, unbindOpening, unbindReport, unbindRunning]);
  const unbindConfirmRef = useLatestRef(unbindConfirm);
  const remoteRef = useLatestRef(remote);
  const openUnbind = useCallback(() => {
    if (unbindAbort.current) return;
    setUnbindConfirm(undefined);
    setUnbindFailed(false);
    setUnbindOpening(true);
    const controller = new AbortController();
    unbindAbort.current = controller;
    void (async () => {
      try {
        const [confirmation, hasOpenMailbox] = await Promise.all([
          api.unbindPreview(controller.signal).catch((err) => {
            controller.abort();
            throw err;
          }),
          readHasOpenMailbox(controller.signal),
        ]);
        if (!alive.current || unbindAbort.current !== controller) return;
        unbindConfirmation.current = confirmation;
        const hostName = devicesRef.current.find((each) => each.kind === 'host');
        const currentAddress = addressRef.current;
        setUnbindConfirm({
          remote: remoteRef.current,
          computer: hostName ? deviceName(t, hostName) : undefined,
          healthConnected: currentAddress?.healthHeld === true,
          hasOpenMailbox,
          releaseAt: currentAddress?.releaseAtIfChangedNow,
          holdDays: currentAddress?.holdDays,
        });
      } catch (error) {
        // Nothing was asked of avibe.bot. Said, never silent; the report read below says what stands.
        if (alive.current && unbindAbort.current === controller) setUnbindFailed(unbindFailure(error));
        void readDevices();
      } finally {
        if (unbindAbort.current === controller) {
          unbindAbort.current = null;
          if (alive.current) setUnbindOpening(false);
        }
      }
    })();
  }, [addressRef, devicesRef, readDevices, readHasOpenMailbox, remoteRef, t]);
  const confirmUnbind = useCallback(() => {
    const confirmation = unbindConfirmation.current;
    const currentConfirm = unbindConfirmRef.current;
    if (!confirmation || !currentConfirm) return;
    setUnbindConfirm({ ...currentConfirm, busy: true });
    void (async () => {
      try {
        await api.unbindCommit(confirmation);
        unbindConfirmation.current = null;
        if (alive.current) markUnbindPressed();
      } catch (error) {
        // A lost answer from afar is expected: remote access stops before the answer arrives.
        if (alive.current && (error instanceof LostAnswer || (error instanceof DevicesApiError && error.code === 'operation_in_progress'))) markUnbindPressed();
        // Refused before it began (an expired confirmation, a binding that changed): said, and it can be pressed again.
        else if (alive.current) setUnbindFailed(unbindFailure(error));
      } finally {
        if (alive.current) setUnbindConfirm(undefined);
        await readDevices();
      }
    })();
  }, [markUnbindPressed, readDevices, unbindConfirmRef]);

  const hasNativeDirect = nativeDirectAvailable();
  const hasNativePathReported = nativeDirectPathReported();
  const pathProp = useMemo(
    () => (preference || hasNativeDirect ? deviceUsing(nativePath, pageVia, hasNativePathReported) : undefined),
    [hasNativeDirect, hasNativePathReported, nativePath, pageVia, preference],
  );
  const measureAvailable = nativeDirectMeasureAvailable();
  const diagnosticsProp = useMemo(
    () => (diagnosticsOpen ? {
      status,
      diagnostics,
      running: diagnosing,
      error: diagnosticsError,
      now,
      // Direct's own details only while direct is on.
      direct: status?.direct?.enabled ? { certificate: directCertificateDate(status.direct.certificate_not_after, now) } : undefined,
      measure: measureAvailable ? measurement : undefined,
    } : undefined),
    [diagnosing, diagnostics, diagnosticsError, diagnosticsOpen, measureAvailable, measurement, now, status],
  );
  const addressProp = useMemo(
    () => (owner ? (address && tracking && !address.operation ? { ...address, operation: { state: 'pending' as const, hostname: tracking.hostname, ...(tracking.isReturn ? { isReturn: true } : {}) } } : address) : undefined),
    [address, owner, tracking],
  );

  const handleUnbindCancel = useCallback(() => {
    unbindAbort.current?.abort();
    unbindAbort.current = null;
    setUnbindOpening(false);
    unbindConfirmation.current = null;
    setUnbindConfirm(undefined);
  }, []);
  const handleRebindCancel = useCallback(() => { void flowRef.current.cancel(); }, [flowRef]);
  const handleBack = useCallback(() => go(DEVICES_PATH), [go]);
  const handleRetry = useCallback(() => { setLoad('loading'); void readConnection(); void readStatus(); }, [readConnection, readStatus]);
  const handlePreferenceChange = useCallback((mode: DirectPreference['mode']) => {
    void setNativeDirectChoice(mode).then((choice) => {
      if (alive.current && choice) setPreference((prev) => keepIfEqual(prev, preferenceOf(choice)));
    });
  }, []);
  const handleOpenDiagnostics = useCallback(() => setDiagnosticsOpen(true), []);
  const handleCloseDiagnostics = useCallback(() => setDiagnosticsOpen(false), []);
  const handleChangeDomain = useCallback(() => go(CONNECTION_ADDRESS_PATH), [go]);
  const handleShowCleanup = useCallback((retired: RetiredName) => setStep({ step: 'cleanup', retired }), []);
  const handleRenameNameChange = useCallback((name: string) => {
    renameRun.current += 1;
    setStep({ step: 'form', name: cleanDomainName(name) });
  }, []);
  const handleRebind = useCallback(() => { setRebindRefused(undefined); setRebindDialog({ kind: 'confirm' }); }, []);
  const handleRebindConfirm = useCallback(() => { setRebindDialog(undefined); void flowRef.current.start(); }, [flowRef]);
  const handleRebindClose = useCallback(() => setRebindDialog(undefined), []);
  const handleRebindInBrowser = useCallback(() => {
    openLinkInNewContext(`${window.location.origin}${CONNECTION_PATH}${CONNECTION_REBIND_HASH}`, 'noopener,noreferrer');
  }, []);

  const timeDisplayKey = useMemo(() => {
    const releaseDates = [
      ...(addressProp?.retired.map((each) => each.releaseAt) ?? []),
      addressProp?.operation?.error?.code === 'name_holding_limit_reached' ? addressProp.operation.error.earliestReleaseAt : undefined,
      renameShown && 'refusal' in renameShown && renameShown.refusal?.code === 'name_holding_limit_reached'
        ? renameShown.refusal.earliestReleaseAt
        : undefined,
    ];
    const pastMask = releaseDates.map((iso) => (iso && Date.parse(iso) <= now ? '1' : '0')).join('');
    return `${computeConnectionTimeDisplayKey(now)}|${pastMask}`;
  }, [addressProp, now, renameShown]);

  return (
    <MemoConnectionPageView
      timeDisplayKey={timeDisplayKey}
      load={load}
      connection={shown}
      tunnel={tunnel}
      remote={remote}
      onHostComputer={onHostComputer}
      now={now}
      via={pageVia === 'direct' ? 'direct' : pageVia === 'other' && remote ? 'tunnel' : null}
      // The shell's own path: the Avibe App, and a Desktop window of another computer's instance.
      // A browser has none, and the page says so.
      path={pathProp}
      preference={preference}
      choiceShell={nativeDirectChoiceShell() ?? undefined}
      // 「仅直连和中继」 where the shell takes it and this instance has direct turned on.
      directOnly={nativeDirectOnlyAvailable() && connection !== null && connection.direct !== 'off' && connection.direct !== 'unknown'}
      refused={refused}
      // A switch the instance has accepted and not written yet waits like one being sent.
      sending={sending ?? connection?.switching?.setting}
      optimize={stableOptimize}
      diagnostics={diagnosticsProp}
      host={owner ? host : undefined}
      unbind={unbind}
      unbindConfirm={unbindConfirm}
      onUnbind={openUnbind}
      onUnbindConfirm={confirmUnbind}
      onUnbindCancel={handleUnbindCancel}
      // A change still being followed with its dialog closed is said in the domain's row even
      // before the instance reports it.
      address={addressProp}
      renameDevices={renameDevicesList}
      rename={renameShown}
      rebind={owner ? rebindState : undefined}
      rebindDialog={rebindDialog}
      rebindOpen={flow.phase === 'waiting' || flow.phase === 'retrying' ? flow.phase : undefined}
      damagedSignIn={damagedCanSignIn ? damagedSignIn.view : undefined}
      onRebindCancel={handleRebindCancel}
      onSignInDamagedBinding={handleSignInDamagedBinding}
      onOpenSignInAgain={handleOpenSignInAgain}
      onCancelSignIn={handleCancelSignIn}
      canReset={Boolean(flow.claimId)}
      rebindNeedsBrowser={hasDesktopClient()}
      rebindBusy={rebindBusy || flowBusy}
      onBack={handleBack}
      onRetry={handleRetry}
      onPreferenceChange={handlePreferenceChange}
      onSettingChange={changeSetting}
      onOptimizeRoute={optimizeRoute}
      onOpenDiagnostics={handleOpenDiagnostics}
      onCloseDiagnostics={handleCloseDiagnostics}
      onRunDiagnostics={runDiagnostics}
      onMeasure={runMeasure}
      onChangeDomain={handleChangeDomain}
      onShowCleanup={handleShowCleanup}
      onRenameNameChange={handleRenameNameChange}
      onRenameContinue={renameContinue}
      onRenameConfirm={renameConfirm}
      onRenameClose={renameClose}
      onRebind={handleRebind}
      onRebindConfirm={handleRebindConfirm}
      onRebindAsNew={offerAsNew}
      onRebindAsNewConfirm={confirmAsNew}
      onRebindClose={handleRebindClose}
      onRebindTurnOn={handleBack}
      // The page's own origin, on this computer: the shell hands a new window to the system browser.
      onRebindInBrowser={handleRebindInBrowser}
    />
  );
}

export default ConnectionPage;
