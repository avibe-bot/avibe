// Settings · Devices, wired: reads the registry, remote access and activity, and feeds
// `DevicesPageView`. Every change goes to the instance and the page then reads again; nothing
// is shown as done before the instance said so. Routes: `/settings/remote-access` (the page) and
// `/settings/remote-access/activity` (the full list).
import { memo, useCallback, useEffect, useMemo, useRef, useState, useSyncExternalStore } from 'react';
import { useTranslation } from 'react-i18next';
import { useLocation, useNavigate } from 'react-router-dom';

import { isTransientUnavailable } from '@/components/workbench/letters/lettersWire';
import { defaultPartnerMailboxClient, hasAnyOpenMailbox } from '@/components/workbench/letters/partnerMailboxApi';
import type { RemoteAccessStatus } from '@/context/ApiContext';
import { useInstanceAuthorization } from '@/context/InstanceAuthorizationContext';
import { hasDesktopClient } from '@/desktop/bridge';
import { useDesktopClaimRequest } from '@/desktop/useDesktopClaimRequest';
import { useToast } from '@/context/ToastContext';
import { withApiDeadline } from '@/lib/apiFetch';
import { pageVia as readPageVia, subscribePageVia } from '@/lib/liveStreamVia';
import { nativeDirectAvailable, nativeDirectPathReported } from '@/lib/native';
import { measureNativeDirect, nativeDirectMeasureAvailable, type DirectMeasurement } from '@/lib/nativeDirectMeasure';
import { onPageReactivated } from '@/lib/pageActivity';
import { openLinkInNewContext } from '@/lib/pwaNavigation';
import { reportRemoteAuthorizationState } from '@/lib/remoteAuth';
import { appDirectWhileOnTunnel, deviceUsing } from '@/lib/remoteAccessDirect';
import { useLatestRef } from '@/lib/useLatestRef';
import { isAuthorizationRefusal } from '@/lib/apiClient/authRefusal';
import { copyTextToClipboard } from '@/lib/utils';
import { useNativeDirectPathState } from '../remoteAccess/useNativeDirectPath';
import { useFriends } from '../workbench/letters/useFriends';
import { DevicesApiError, LostAnswer, devicesApi as api } from './api';
import { awayOnClaim, returnRefusal } from './claimFlow';
import { DevicesPageView, type DevicesPageViewProps } from './DevicesPageView';
import { computeDevicesTimeDisplayKey, enrichDevicesWithActivity, keepIfEqual, useStableOptimizeState } from './devicesPerf';
import { deviceName } from './format';
import { DEVICES_WAITING_EVENT } from '@/lib/devicesWaiting';
import { AVIBE_DOWNLOAD_URL, CONNECTION_PATH, CONNECTION_REBIND_HASH, DEVICES_ACTIVITY_PATH, DEVICES_PATH, HEALTH_RECONNECT_AFTER_SIGN_IN, NAME_WITH_ORIGINAL_ACCOUNT, instanceUrl } from './paths';
import { functionOffNeedsConfirm, remoteDevices, turnOffNeedsConfirm } from './rules';
import type {
  AddKind, ClaimDone, ClaimProblem, DamagedSignInView, Device, DeviceActivity, DevicesConfirm, FunctionKind, GuardState, Reach, RebindDialog, RebindState, ThisDeviceMeasure, ThisDeviceRoute, WaitingAnswer,
} from './types';
import { useClaimFlow, type ClaimEnd } from './useClaimFlow';
import { useDamagedSignIn } from './useDamagedSignIn';
import { useNow } from './useNow';
import { useOptimizeRoute } from './useOptimizeRoute';
import { usePasskey } from './usePasskey';
import { useRebindOffered } from './useRebindOffered';
import { claimProblem, connectorConfirmedStopped, connectorPresenceNotStopped, rebindRefusal, rebindUnavailable, tunnelFromStatus, type DevicesSnapshot } from './wire';

const REFRESH_MS = 30_000;
/** A follow reads again this long after the read before it answered: soon at first, then less often. */
const FOLLOW_STEPS_MS = [2_000, 4_000, 8_000, 15_000];
/** How long one thing is followed. After that the ordinary refresh is what reads. */
const FOLLOW_FOR_MS = 120_000;
/** Bound on holding the finishing spinner after damaged sign-in reaches `bound` while waiting for the first status read. */
const DAMAGED_SIGN_IN_SETTLE_MS = 10_000;
const EMPTY: DevicesSnapshot = { devices: [], unlinkedHealth: [], signedOut: [], bulk: null, deviceClearAction: null };
const MemoDevicesPageView = memo(
  function MemoDevicesPageView({
    timeDisplayKey: _timeDisplayKey,
    ...props
  }: DevicesPageViewProps & { timeDisplayKey: string }) {
    void _timeDisplayKey;
    return <DevicesPageView {...props} />;
  },
  (prev, next) => {
    const keys = Object.keys(next) as Array<keyof typeof next>;
    if (keys.length !== Object.keys(prev).length) return false;
    for (const key of keys) {
      // Raw `now` ticks are gated by `timeDisplayKey` (calendar day, relative-time buckets, and unbind releaseAt crossing).
      if (key === 'now') continue;
      if (!Object.is(prev[key], next[key])) return false;
    }
    return true;
  },
);

const hostOf = (status: RemoteAccessStatus | null): string | null => {
  if (!status?.public_url) return null;
  try {
    return new URL(status.public_url).host;
  } catch {
    return null;
  }
};

type ActivityFeed = { items: DeviceActivity[]; cursor: string | null; extended: boolean };

/**
 * The newest page, read again, joined to the activity already listed. While only that page is
 * listed it simply replaces it. Once older pages were read, the entries the new page no longer
 * carries stay (they were pushed down by newer ones, not removed), and the cursor keeps pointing
 * past the oldest entry listed. If the two do not meet at all, more happened than a page holds:
 * the list starts over from the newest page rather than hide a gap.
 */
function joinNewest(current: ActivityFeed, page: { items: DeviceActivity[]; nextCursor: string | null }): ActivityFeed {
  const fresh = new Set(page.items.map((each) => each.id));
  if (!current.extended || !current.items.some((each) => fresh.has(each.id))) {
    return { items: page.items, cursor: page.nextCursor, extended: false };
  }
  return { items: [...page.items, ...current.items.filter((each) => !fresh.has(each.id))], cursor: current.cursor, extended: true };
}

export function DevicesPage() {
  const { t, i18n } = useTranslation();
  const navigate = useNavigate();
  const location = useLocation();
  const { showToast } = useToast();
  /** The switch for new devices, from the press until the page has read how it stands, and the lines after turning it on. */
  const [guardChange, setGuardChange] = useState<GuardState | null>(null);
  const { remote, capabilities, instanceKind, letters } = useInstanceAuthorization();
  const rebindOffered = useRebindOffered();
  // The instance's owner, not everyone who may operate it: only the owner is answered on what
  // this page shows about the instance itself.
  const owner = capabilities.is_instance_owner;
  // A member who may operate the instance keeps the switch and 「优化线路」 (the contract of
  // docs/plans/member-instance-operations.md); binding and everything else stay the owner's.
  const operate = !owner && capabilities.can_manage_instance;
  const reads = owner || operate;

  const [status, setStatus] = useState<RemoteAccessStatus | null>(null);
  const [statusRead, setStatusRead] = useState<'loading' | 'known' | 'unknown'>('loading');
  const [credentialsDamaged, setCredentialsDamaged] = useState(false);
  const [bindingRejected, setBindingRejected] = useState(false);
  const [damagedRebind, setDamagedRebind] = useState<Extract<RebindState, { state: 'damaged' }> | null>(null);
  /** Tracks whether `GET /api/remote-access/rebind` has answered since credentials became damaged,
   *  so the old clearing fallback never flashes while the overview is still in flight or unreachable. */
  const [damagedOverviewMode, setDamagedOverviewMode] = useState<'pending' | 'signIn' | 'clearOnly'>('pending');
  const [damagedResetDialog, setDamagedResetDialog] = useState<RebindDialog | undefined>();
  const [damagedResetBusy, setDamagedResetBusy] = useState(false);
  const damagedResetConfirmation = useRef<string | null>(null);
  const damagedResetAbort = useRef<AbortController | null>(null);
  /** Holds the finishing spinner after damaged sign-in reports `bound` until the first post-bound status read settles. */
  const [settlingDamagedSignIn, setSettlingDamagedSignIn] = useState(false);
  const settlingDamagedSignInRef = useRef(false);
  const settlingMinRead = useRef(0);
  const settlingTimer = useRef<number | undefined>(undefined);
  const credentialsDamagedRef = useLatestRef(credentialsDamaged);
  const damagedSignInActiveRef = useRef(false);
  const clearSettlingTimer = useCallback(() => {
    if (settlingTimer.current !== undefined) {
      window.clearTimeout(settlingTimer.current);
      settlingTimer.current = undefined;
    }
  }, []);
  useEffect(() => () => {
    clearSettlingTimer();
    settlingDamagedSignInRef.current = false;
  }, [clearSettlingTimer]);
  const [healthReconnectNotice, setHealthReconnectNotice] = useState(
    () => (location.state as Record<string, unknown> | null)?.[HEALTH_RECONNECT_AFTER_SIGN_IN] === true,
  );
  const lettersEnabledRef = useLatestRef(letters === true && owner);
  const [snapshot, setSnapshot] = useState<DevicesSnapshot>(EMPTY);
  const [listRead, setListRead] = useState<'loading' | 'known' | 'unknown'>('loading');
  const [activityRead, setActivityRead] = useState<'loading' | 'known' | 'unknown'>('loading');
  const now = useNow();
  /** When this page itself turned remote access on or finished binding: for a minute after, a
   *  connector with no connection yet is still registering, not lost. */
  const [startedAt, setStartedAt] = useState<number | null>(null);
  const justStarted = startedAt !== null && now - startedAt < 60_000;
  // Everything read so far, newest first, with the cursor that continues it. A refresh reads the
  // newest page again and joins it to what is already listed, so no entry between them is lost.
  const [feed, setFeed] = useState<{ items: DeviceActivity[]; cursor: string | null; extended: boolean }>({ items: [], cursor: null, extended: false });
  const [loadingOlder, setLoadingOlder] = useState(false);
  const names = useRef<(id: string | undefined) => string | null>(() => null);
  const [unrecognizedChange, setUnrecognizedChange] = useState<{ hostname: string } | undefined>();
  const [detail, setDetail] = useState<string | undefined>();
  const [answering, setAnswering] = useState<WaitingAnswer | null>(null);
  const detailRef = useLatestRef(detail);
  const [confirm, setConfirm] = useState<DevicesConfirm | undefined>();
  const [add, setAdd] = useState<AddKind | undefined>();
  const [busy, setBusy] = useState(false);
  const [switching, setSwitching] = useState(false);
  const [problem, setProblem] = useState<'functionNeedsDevice' | 'failed' | 'storageClearFailed' | 'gone' | 'lost' | 'offFromAfar' | 'closedFromAfar' | 'restrictedFromAfar' | undefined>();
  // The callback's own refusal arrives as one allowlisted word in the address, read once here.
  const [returned] = useState(() => returnRefusal(location.search));
  // A bind-again started from the connection page comes back here (the claim's return is one
  // fixed address): it is followed there, with the callback's word if there is one. Only that one
  // arrival is handed on: the same tab opening Devices later, while the attempt is still kept for
  // what only its starter may do, is an ordinary visit (the claim flow ends the trip once this
  // page has been shown).
  const [rebindReturn] = useState(() => awayOnClaim('rebind'));
  const [claimDone, setClaimDone] = useState<ClaimDone | undefined>();
  const handleCloseClaimDone = useCallback(() => setClaimDone(undefined), []);
  const [claimIssue, setClaimIssue] = useState<ClaimProblem | undefined>(() => (returned && !rebindReturn ? claimProblem(returned) : undefined));
  const alive = useRef(true);
  const readCount = useRef(0);
  /** A turn-off from this remote device is waiting for its answer: a read that fails meanwhile is
   *  the tunnel going, not a state that cannot be read, and is not said as such. */
  const closingFromAfar = useRef(false);
  /** 「只允许这台电脑」 pressed from another device is waiting for its answer: the same holds. */
  const restrictingFromAfar = useRef(false);

  const go = useCallback((to: string, replace = false) => navigate(to, { state: location.state, replace }), [location.state, navigate]);

  const language = i18n.resolvedLanguage || i18n.language;
  // Nothing is read while letters are not on here.
  const { own } = useFriends();
  const ownAvibes = useMemo(() => own.filter((each) => each.state === 'friend').map((each) => each.avibe), [own]);

  const localOwner = !remote && owner;

  /** Reads the page again. Says whether remote access's state could be read, and what it was.
   *  `once`: after a change that may have closed the way here, where no answer is the answer. */
  const load = useCallback(async (once = false): Promise<{ readable: boolean; status: RemoteAccessStatus | null }> => {
    const mine = ++readCount.current;
    const current = () => alive.current && mine === readCount.current;
    let statusSettled = false;
    let clearDamagedAfterStatus = false;
    let healthDamagedAnswer: boolean | null = null;
    let settledStatusAllowsClear = false;
    if (localOwner) {
      const rebindPromise = api.rebind();
      void rebindPromise
        .then((rebindState) => {
          if (!current()) return;
          setBindingRejected('rejected' in rebindState && rebindState.rejected === true);
        })
        .catch((error) => {
          if (!current()) return;
          if (error instanceof DevicesApiError && (error.status === 404 || rebindUnavailable(error.code) !== null)) {
            setBindingRejected(false);
          }
        });
      void api.remoteCredentialsDamaged()
        .then((next) => {
          if (!current() || next === null) return;
          healthDamagedAnswer = next;
          if (!next) {
            // Never drop the damaged card before this load's status read settles (or while a post-bound
            // settle is holding the finishing spinner), else stale `running: false` briefly flashes "off".
            if (settlingDamagedSignInRef.current || (reads && !statusSettled)) {
              clearDamagedAfterStatus = true;
              return;
            }
            // While an active sign-in claim is still being followed, only clear early if this load's
            // status already confirms the connector is running; otherwise let `bound` settle it so a
            // refresh caught between saving credentials and starting the connector never flashes "off".
            if (damagedSignInActiveRef.current && reads && !settledStatusAllowsClear) {
              return;
            }
            setCredentialsDamaged(false);
            setDamagedRebind(null);
            setDamagedOverviewMode('pending');
            return;
          }
          setCredentialsDamaged(true);
          void rebindPromise
            .then((rebindState) => {
              if (!current()) return;
              if (rebindState.state === 'damaged' && rebindState.canSignIn === true) {
                setDamagedRebind((prev) => keepIfEqual(prev, rebindState));
                setDamagedOverviewMode('signIn');
              } else {
                // Any real answer that does not offer sign-in (can_sign_in: false, or
                // next_action: null while an earlier pairing recovers) falls back to the row
                // leading to Connection instead of leaving the card without an action.
                setDamagedRebind(null);
                setDamagedOverviewMode('clearOnly');
              }
            })
            .catch((error) => {
              if (!current()) return;
              // Any real HTTP refusal from the instance (404 on an older build, 403
              // direct_loopback_required through a trusted proxy, etc.) falls back to the row
              // leading to Connection; only a lost/unreadable answer stays pending.
              if (error instanceof DevicesApiError) {
                setDamagedRebind(null);
                setDamagedOverviewMode('clearOnly');
              }
            });
        })
        .catch(() => undefined);
    }
    const [devices, remoteRead] = await Promise.allSettled([
      once ? api.devices(language, true) : api.devices(language),
      reads ? (once ? api.status(true) : api.status()) : Promise.resolve(null),
    ]);
    statusSettled = true;
    const read = remoteRead.status === 'fulfilled' && remoteRead.value && typeof remoteRead.value.paired === 'boolean' ? remoteRead.value : null;
    settledStatusAllowsClear = read !== null && (read.running || read.pid_state === 'unknown' || connectorPresenceNotStopped(read));
    const result = { readable: read !== null, status: read };
    if (!current()) return result;
    if (devices.status === 'fulfilled') {
      setSnapshot((prev) => keepIfEqual(prev, devices.value));
      setListRead('known');
      // Drop any open Clear confirmation whose action the instance no longer offers.
      setConfirm((current) => {
        if (current === 'storage-clear' && devices.value.deviceClearAction !== 'storage') return undefined;
        if (current === 'health-clear' && devices.value.deviceClearAction !== 'health') return undefined;
        return current;
      });
    } else {
      if (isAuthorizationRefusal(devices.reason)) {
        setSnapshot(EMPTY);
        setListRead('unknown');
        setFeed({ items: [], cursor: null, extended: false });
        setActivityRead('unknown');
      } else {
        // A list that could not be read is not an empty list; one read before stays as it was.
        setListRead((current) => (current === 'known' ? current : 'unknown'));
        setActivityRead((current) => (current === 'known' ? current : 'unknown'));
      }
    }
    if (reads) {
      if (remoteRead.status === 'fulfilled' && remoteRead.value && typeof remoteRead.value.paired === 'boolean') {
        const nextStatus = remoteRead.value;
        setStatus((prev) => keepIfEqual(prev, nextStatus));
        setStatusRead('known');
        // Read again through a tunnel that was supposed to be gone: it was not turned off after
        // all. What is known is only that the answer was lost.
        if (nextStatus.running || connectorPresenceNotStopped(nextStatus)) {
          setProblem((current) => (current === 'offFromAfar' || current === 'closedFromAfar' ? 'lost' : current));
        }
      } else if (!closingFromAfar.current && !restrictingFromAfar.current) {
        setStatusRead('unknown');
      }
    }
    if (settlingDamagedSignInRef.current && mine >= settlingMinRead.current) {
      clearSettlingTimer();
      settlingDamagedSignInRef.current = false;
      setSettlingDamagedSignIn(false);
      // Respect a post-bound health read that still reports damaged rather than discarding it.
      if (healthDamagedAnswer !== true) {
        setCredentialsDamaged(false);
        setDamagedRebind(null);
        setDamagedOverviewMode('pending');
      }
    } else if (clearDamagedAfterStatus && (!damagedSignInActiveRef.current || !reads || settledStatusAllowsClear)) {
      setCredentialsDamaged(false);
      setDamagedRebind(null);
      setDamagedOverviewMode('pending');
    }
    if (devices.status !== 'fulfilled') return result;
    // A device signed out lately is no longer listed: its sign-out receipt still has its name, so the
    // activity names it rather than saying 「一台已不在列表里的设备」.
    const byId = new Map<string, string>(devices.value.signedOut.flatMap((each) => (each.deviceId && each.device ? [[each.deviceId, each.device] as const] : [])));
    for (const each of devices.value.devices) byId.set(each.id, deviceName(t, each));
    const nameOf = (id: string | undefined) => (id ? byId.get(id) ?? null : null);
    names.current = nameOf;
    // Every signed-in caller may read their own devices' activity (`GET /api/devices/activity`);
    // the instance address check stays Owner-only.
    const [events, address] = await Promise.allSettled([
      once ? api.activity(nameOf, undefined, undefined, true) : api.activity(nameOf),
      owner ? (once ? api.address(true) : api.address()) : Promise.resolve(null),
    ]);
    if (!current()) return result;
    if (events.status === 'fulfilled') {
      const page = events.value;
      setFeed((current) => keepIfEqual(current, joinNewest(current, page)));
      setActivityRead('known');
    } else if (isAuthorizationRefusal(events.reason)) {
      setFeed({ items: [], cursor: null, extended: false });
      setActivityRead('unknown');
    } else {
      setActivityRead((current) => (current === 'known' ? current : 'unknown'));
    }
    // The notice must be seen; a failed read leaves the last answer as it was.
    if (owner && address.status === 'fulfilled') {
      const nextUnrecognized = address.value?.unrecognizedChange ? { hostname: address.value.unrecognizedChange.hostname } : undefined;
      setUnrecognizedChange((prev) => keepIfEqual(prev, nextUnrecognized));
    }
    return result;
  }, [clearSettlingTimer, language, localOwner, owner, reads, t]);

  const onEnd = useCallback((end: ClaimEnd) => {
    if (end.state === 'bound' || end.code === 'already_bound') {
      if (end.state === 'bound') {
        setStartedAt(Date.now());
        const { hostname: host, email, organization, shared, replaces, replacesPerhaps } = end.claim;
        if (host && email && (organization || shared || replaces)) setClaimDone({ host, email, organization, shared, replaces, replacesPerhaps });
      }
      setClaimIssue(undefined);
    } else {
      setClaimIssue(claimProblem(end.code === 'no_answer' ? undefined : end.code, {
        claimId: end.claimId, seconds: end.seconds, confirmingEmail: end.claim?.confirmingEmail,
      }));
    }
    void load();
  }, [load]);
  const flow = useClaimFlow({ kind: 'claim', locale: i18n.language, onEnd, returned });
  const claimRequest = useDesktopClaimRequest('devices');

  // One navigation settles the address this page was opened at: on to the connection page for a
  // bind-again, else the callback's word is removed. Never both, or the second undoes the first.
  useEffect(() => {
    const params = new URLSearchParams(location.search);
    if (rebindReturn) {
      navigate({ pathname: CONNECTION_PATH, search: returned ? `?claim_error=${returned}` : '' }, { replace: true, state: location.state });
      return;
    }
    if (!params.has('claim_error')) return;
    params.delete('claim_error');
    const search = params.toString();
    navigate({ pathname: location.pathname, search: search ? `?${search}` : '' }, { replace: true, state: location.state });
  }, [location.pathname, location.search, location.state, navigate, rebindReturn, returned]);

  // Consume the one-shot health-reconnect navigation flag so dismissing and returning from
  // Connection never brings the notice back.
  useEffect(() => {
    const state = location.state as Record<string, unknown> | null;
    if (!state || !(HEALTH_RECONNECT_AFTER_SIGN_IN in state)) return;
    const rest = { ...state };
    delete rest[HEALTH_RECONNECT_AFTER_SIGN_IN];
    navigate(
      { pathname: location.pathname, search: location.search, hash: location.hash },
      { replace: true, state: Object.keys(rest).length > 0 ? rest : null },
    );
  }, [location.hash, location.pathname, location.search, location.state, navigate]);

  useEffect(() => {
    alive.current = true;
    if (rebindReturn) return () => { alive.current = false; };
    queueMicrotask(() => { void load(); });
    const refresh = () => { if (document.visibilityState === 'visible') void load(); };
    const timer = window.setInterval(refresh, REFRESH_MS);
    const stop = onPageReactivated(refresh);
    return () => {
      alive.current = false;
      damagedResetAbort.current?.abort();
      damagedResetAbort.current = null;
      window.clearInterval(timer);
      stop();
    };
  }, [load, rebindReturn]);

  const onStatus = useCallback((next: RemoteAccessStatus) => {
    setStatus((prev) => keepIfEqual(prev, next));
  }, []);
  const { optimize, recovering, run: optimizeRoute } = useOptimizeRoute({ status, now, onStatus, refresh: load });
  const stableOptimize = useStableOptimizeState(optimize);
  // An evaluation that is running, and a connector still starting or connecting, are followed until they end.
  const damaged = localOwner && (credentialsDamaged || settlingDamagedSignIn);
  const connectorStopped = statusRead === 'known' && connectorConfirmedStopped(status);
  const refused = localOwner && bindingRejected && !damaged && connectorStopped;
  const connectorUnconfirmed = statusRead === 'known'
    && status !== null
    && !status.running
    && (connectorPresenceNotStopped(status) || (localOwner && bindingRejected && !damaged && !connectorStopped));
  const damagedCanSignIn = damaged && !settlingDamagedSignIn && damagedOverviewMode === 'signIn';
  const handleDamagedSignInBound = useCallback((healthReconnect: boolean) => {
    reportRemoteAuthorizationState('changed');
    if (healthReconnect) setHealthReconnectNotice(true);
    if (credentialsDamagedRef.current) {
      clearSettlingTimer();
      settlingDamagedSignInRef.current = true;
      settlingMinRead.current = readCount.current + 1;
      setSettlingDamagedSignIn(true);
      settlingTimer.current = window.setTimeout(() => {
        settlingTimer.current = undefined;
        if (!alive.current || !settlingDamagedSignInRef.current) return;
        settlingDamagedSignInRef.current = false;
        setSettlingDamagedSignIn(false);
        setCredentialsDamaged(false);
        setDamagedRebind(null);
        setDamagedOverviewMode('pending');
        setStatusRead('unknown');
      }, DAMAGED_SIGN_IN_SETTLE_MS);
    } else {
      setDamagedRebind(null);
      setDamagedOverviewMode('pending');
    }
    void load();
  }, [clearSettlingTimer, credentialsDamagedRef, load]);
  const damagedSignIn = useDamagedSignIn({
    enabled: damagedCanSignIn,
    initialAttempt: damagedRebind?.attempt ?? null,
    locale: i18n.language,
    onBound: handleDamagedSignInBound,
  });
  useEffect(() => {
    damagedSignInActiveRef.current = damagedSignIn.view.phase !== 'idle';
  }, [damagedSignIn.view.phase]);
  const startingStill = justStarted && Boolean(status) && (!status?.paired || !hostOf(status) || !(status.running || status.pid_state === 'unknown'));
  const connecting = !refused && (startingStill || (Boolean(status?.running) && tunnelFromStatus(status, now, justStarted).state === 'connecting'));
  // An unbinding the instance carries on with, or a passing unknown connector presence, is followed too.
  const unbinding = snapshot.unbind?.state === 'unbinding';
  const following = recovering || connecting || unbinding || connectorUnconfirmed;
  useEffect(() => {
    if (!following) return undefined;
    // One read at a time, the next timed from the answer. On a fixed 2 s interval a list that
    // takes longer than that was read again before it answered: each read replaced the one before
    // (`readCount`), none was applied, so what was followed never ended and the page read without end.
    let until = Date.now() + FOLLOW_FOR_MS;
    let step = 0;
    let timer: number | undefined;
    let reading = false;
    let stopped = false;
    const again = () => {
      if (stopped || Date.now() >= until) return;
      timer = window.setTimeout(() => {
        reading = true;
        void load().catch(() => undefined).then(() => {
          reading = false;
          again();
        });
      }, FOLLOW_STEPS_MS[Math.min(step, FOLLOW_STEPS_MS.length - 1)]);
      step += 1;
    };
    again();
    // The two minutes bound reading while nobody looks. Back on the page, what is still followed
    // is followed from the start again.
    const stopReturn = onPageReactivated(() => {
      until = Date.now() + FOLLOW_FOR_MS;
      step = 0;
      window.clearTimeout(timer);
      if (!reading) again();
    });
    return () => {
      stopped = true;
      window.clearTimeout(timer);
      stopReturn();
    };
  }, [following, load]);

  const activity = feed.items;
  const nextCursor = feed.cursor;
  const loadOlder = useCallback(async () => {
    if (!nextCursor || loadingOlder) return;
    setLoadingOlder(true);
    try {
      const page = await api.activity(names.current, nextCursor);
      if (!alive.current) return;
      setFeed((current) => {
        // Only the page that continues what is listed now is appended.
        if (current.cursor !== nextCursor) return current;
        const seen = new Set(current.items.map((each) => each.id));
        return { items: [...current.items, ...page.items.filter((each) => !seen.has(each.id))], cursor: page.nextCursor, extended: true };
      });
    } catch {
      // The list stays as it is; the button is still there to ask again.
    } finally {
      if (alive.current) setLoadingOlder(false);
    }
  }, [loadingOlder, nextCursor]);

  const pageVia = useSyncExternalStore(subscribePageVia, readPageVia, () => null);
  const { snapshot: nativePath, settled: nativePathSettled } = useNativeDirectPathState(pageVia);
  const hasNativeDirect = nativeDirectAvailable();
  const hasNativePathReported = nativeDirectPathReported();
  const canMeasure = nativeDirectMeasureAvailable();
  const nativePreferred = nativePath?.preferred ?? null;
  const nativePathKind = nativePath?.path ?? null;
  const nativeScope = nativePath?.scope ?? null;
  const nativeRttMs = nativePath?.rttMs ?? null;

  // Once remote access was turned off from afar, the list on the page is the last one read: the
  // connections it names are the ones that were just closed, so no path is said for them.
  const closed = problem === 'offFromAfar' || problem === 'closedFromAfar';
  const thisDeviceRoute = useMemo<ThisDeviceRoute | undefined>(() => {
    if (!hasNativeDirect || closed) return undefined;
    const snap = nativePreferred === null
      ? null
      : { preferred: nativePreferred, path: nativePathKind, scope: nativeScope, rttMs: nativeRttMs, lastConnection: null };
    const using = deviceUsing(snap, pageVia, hasNativePathReported);
    if (!using) return undefined;
    const appDirect = appDirectWhileOnTunnel(snap, pageVia, hasNativePathReported);
    return appDirect ? { using, appDirect } : { using };
  }, [closed, hasNativeDirect, hasNativePathReported, nativePathKind, nativePreferred, nativeRttMs, nativeScope, pageVia]);

  // In-place speed test (shipped `direct.measure`): runs automatically ONCE when the Devices page
  // opens in the App, never polled; manual ↻ runs again; at most one measurement in flight; ignores
  // results after unmount.
  const [measurement, setMeasurement] = useState<{ running?: boolean; result?: DirectMeasurement; error?: 'busy' | 'failed' }>({});
  const measureAliveRef = useRef(true);
  const measuringRef = useRef(false);
  const autoMeasuredRef = useRef(false);
  useEffect(() => {
    measureAliveRef.current = true;
    return () => {
      measureAliveRef.current = false;
    };
  }, []);
  const handleMeasureRoute = useCallback(() => {
    if (!nativeDirectMeasureAvailable() || measuringRef.current) return;
    measuringRef.current = true;
    setMeasurement((current) => ({ result: current.result, running: true }));
    void measureNativeDirect()
      .catch(() => 'failed' as const)
      .then((answer) => {
        measuringRef.current = false;
        if (!measureAliveRef.current) return;
        setMeasurement((current) => (typeof answer === 'string' ? { result: current.result, error: answer } : { result: answer }));
      });
  }, []);
  useEffect(() => {
    if (!thisDeviceRoute || !canMeasure || autoMeasuredRef.current) return;
    autoMeasuredRef.current = true;
    handleMeasureRoute();
  }, [canMeasure, handleMeasureRoute, thisDeviceRoute]);
  const thisDeviceMeasure = useMemo<ThisDeviceMeasure | undefined>(() => {
    if (!thisDeviceRoute) return undefined;
    return {
      available: canMeasure,
      running: measurement.running,
      result: measurement.result,
      error: measurement.error,
    };
  }, [canMeasure, measurement.error, measurement.result, measurement.running, thisDeviceRoute]);
  const devices = useMemo<Device[]>(
    () => enrichDevicesWithActivity(snapshot.devices, activity, closed),
    [activity, closed, snapshot.devices],
  );
  const opened = useMemo(() => devices.find((each) => each.id === detail), [detail, devices]);
  const selfAccount = useMemo(() => devices.find((each) => each.self)?.account, [devices]);
  const host = useMemo(() => hostOf(status), [status]);

  const desktopClient = hasDesktopClient();
  const statusPaired = status?.paired;
  const statusRunning = status?.running;
  // Only at this computer: anywhere else turning it off would shut him out.
  const statusStuck = localOwner && status?.enabled === true && status.local_reconnect_available === true;
  const statusPidState = status?.pid_state;
  const statusDirectOn = status?.direct?.enabled === true && status.direct.state === 'running';
  const liveTunnel = status && (statusRunning || statusPidState === 'unknown')
    ? tunnelFromStatus(status, now, justStarted)
    : null;
  const liveTunnelState = liveTunnel?.state;
  const liveTunnelMs = liveTunnel?.ms;
  const flowLostHost = flow.lost?.host;
  const hasFlowLost = Boolean(flow.lost);

  const reach = useMemo<Reach>((): Reach => {
    if (hasFlowLost) return { state: 'moved', host: flowLostHost };
    if (flow.phase === 'waiting') return { state: 'starting', waiting: true };
    if (flow.phase === 'retrying') return { state: 'starting', retrying: true };
    if (flow.phase === 'binding') return { state: 'starting' };
    if (statusRead !== 'known' || statusPaired === undefined) return statusRead === 'loading' ? { state: 'loading' } : { state: 'unknown' };
    // Just after this page turned it on or bound it, a state read before that (not bound, not
    // running) is not a close: nothing closed it, so it is still starting.
    if (startingStill) return { state: 'starting' };
    // Inside Avibe Desktop this computer is bound by the App's own account sign-in, not by a claim
    // from this page.
    // Binding is the owner's: anyone else is offered nothing on an instance that is not bound.
    // A damaged binding reads as not bound, but it is not the ordinary off state: binding from here
    // cannot recover it, so its own card comes first.
    const unbound = !host || (!statusPaired && !damaged);
    if (unbound && !owner) return { state: 'unknown' };
    // An Avibe this computer's own record calls an organization's is not bound by a person's claim,
    // from here or from the App: the page says so and offers nothing.
    if (unbound && instanceKind === 'organization') return { state: 'off', surface: 'browser', problem: { code: 'organization' } };
    if (unbound && desktopClient) return { state: 'off', surface: 'desktop', busy: claimRequest.requested, refused: claimRequest.refused };
    if (unbound) return { state: 'off', surface: 'browser', busy: flow.phase === 'sending', problem: claimIssue };
    if (refused) return { state: 'refused', host, account: owner ? selfAccount : undefined };
    const organization = instanceKind === 'organization';
    // Show the sign-in row only while sign-in is offered or a claim is actively running. If the
    // overview stops offering sign-in after a refusal, fall back to the Connection row with the
    // refusal sentence kept — never leave a ready-looking sign-in button that does nothing.
    const showDamagedSignIn = damaged && (settlingDamagedSignIn || damagedCanSignIn || damagedSignIn.view.phase !== 'idle');
    const activeDamagedSignIn: DamagedSignInView = settlingDamagedSignIn ? { phase: 'finishing' } : damagedSignIn.view;
    const damagedSignInProp = showDamagedSignIn
      ? (damagedResetBusy ? { ...activeDamagedSignIn, clearing: true } : activeDamagedSignIn)
      : undefined;
    const fallbackRefusal = damaged && !showDamagedSignIn ? damagedSignIn.view.refusal : undefined;
    const damagedFlags = damaged
      ? {
        damaged: true,
        ...(damagedOverviewMode === 'pending' && !showDamagedSignIn ? { damagedActionReady: false } : {}),
        ...(fallbackRefusal ? { damagedRefusal: fallbackRefusal } : {}),
        ...(organization ? { organization: true } : {}),
        ...(damagedSignInProp ? { damagedSignIn: damagedSignInProp } : {}),
      }
      : undefined;
    if (statusRunning || statusPidState === 'unknown' || connectorUnconfirmed) {
      return {
        state: 'on',
        host,
        // The owner's own account, where this session carries one (at the computer itself it does not).
        account: owner ? selfAccount : undefined,
        tunnel: connectorUnconfirmed ? 'unknown' : (liveTunnelState ?? 'unknown'),
        ms: connectorUnconfirmed ? undefined : liveTunnelMs,
        direct: statusDirectOn,
        busy: switching,
        ...damagedFlags,
      };
    }
    return { state: 'paused', host, account: owner ? selfAccount : undefined, busy: switching, ...(statusStuck && !damaged ? { stuck: true } : {}), ...damagedFlags };
  }, [
    claimIssue,
    claimRequest.refused,
    claimRequest.requested,
    connectorUnconfirmed,
    damaged,
    damagedCanSignIn,
    damagedOverviewMode,
    damagedResetBusy,
    damagedSignIn.view,
    desktopClient,
    flow.phase,
    flowLostHost,
    hasFlowLost,
    host,
    instanceKind,
    liveTunnelMs,
    liveTunnelState,
    owner,
    refused,
    selfAccount,
    settlingDamagedSignIn,
    startingStill,
    statusDirectOn,
    statusPaired,
    statusPidState,
    statusRead,
    statusRunning,
    statusStuck,
    switching,
  ]);

  // An answer that never arrived says nothing about what happened: the page reads again and says
  // that it does not know, never that it failed.
  const failed = useCallback((error: unknown) => {
    if (error instanceof LostAnswer) setProblem('lost');
    else if (error instanceof DevicesApiError && error.status === 404) setProblem('gone');
    else setProblem('failed');
  }, []);

  const act = useCallback(async (work: () => Promise<void>) => {
    setBusy(true);
    setProblem(undefined);
    try {
      await work();
    } catch (error) {
      failed(error);
    } finally {
      if (alive.current) {
        setBusy(false);
        setConfirm(undefined);
      }
      await load();
    }
  }, [failed, load]);

  const switchRemoteAccess = useCallback(async (on: boolean) => {
    setSwitching(true);
    setProblem(undefined);
    // Turning it off is the one explicit close: whatever this page started is over.
    if (!on) setStartedAt(null);
    if (!on && remote) closingFromAfar.current = true;
    let outcome: 'done' | 'refused' | 'none' = 'none';
    let refusal: unknown;
    try {
      const answer = on ? await api.start() : await api.stop();
      outcome = answer.ok === false ? 'refused' : 'done';
      if (on && outcome === 'done') setStartedAt(Date.now());
    } catch (error) {
      if (!(error instanceof LostAnswer)) {
        outcome = 'refused';
        refusal = error;
      }
    }
    const refused = () => (refusal ? failed(refusal) : setProblem('failed'));
    if (!on && remote) {
      closingFromAfar.current = false;
      // From a remote device, turning it off stops the tunnel this page speaks through, so what the
      // stop request got back (an answer, an error the network made up, nothing) says nothing by
      // itself (Product, 2026-11-23). The state, read once more, decides: not readable is the
      // tunnel gone; read and off is off; read and still on is the only case the answer is taken
      // at its word. Whether the answer said done only picks the sentence.
      const read = await load(true);
      if (!alive.current) return;
      setSwitching(false);
      setConfirm(undefined);
      if (!read.readable) setProblem(outcome === 'done' ? 'closedFromAfar' : 'offFromAfar');
      else if (!(read.status?.running || connectorPresenceNotStopped(read.status))) setProblem('closedFromAfar');
      else if (outcome === 'done') setProblem('closedFromAfar');
      else if (outcome === 'refused') refused();
      else setProblem('lost');
      return;
    }
    if (outcome === 'refused') refused();
    else if (outcome === 'none') failed(new LostAnswer());
    if (alive.current) {
      setSwitching(false);
      setConfirm(undefined);
    }
    await load();
  }, [failed, load, remote]);

  // 「只允许这台电脑」: one request, with no address in it, then the row is read again here. It ends
  // no sign-in and stops no notification; it only closes opening Avibe from the network.
  const restrictToThisComputer = useCallback(async (fromAfar: boolean) => {
    if (!fromAfar) return act(async () => { await api.restrictToThisComputer(); });
    // From another device this is the last thing it can do here: once the change is in force
    // nothing is answered to it any more. The answer says whether it was made; reading again
    // says whether this device was shut out.
    setBusy(true);
    setProblem(undefined);
    restrictingFromAfar.current = true;
    let outcome: 'done' | 'refused' | 'none' = 'none';
    let refusal: unknown;
    try {
      await api.restrictToThisComputer();
      outcome = 'done';
    } catch (error) {
      if (!(error instanceof LostAnswer)) {
        outcome = 'refused';
        refusal = error;
      }
    }
    const read = await load(true);
    restrictingFromAfar.current = false;
    if (!alive.current) return undefined;
    setBusy(false);
    setConfirm(undefined);
    if (outcome === 'refused') failed(refusal);
    else if (outcome === 'none') failed(new LostAnswer());
    // Answered, and this device can no longer read anything: that is the change in force.
    else if (!read.readable) setProblem('restrictedFromAfar');
    return undefined;
  }, [act, failed, load]);

  const signOut = useCallback((device: Device) => act(async () => {
    await api.signOut(device.id);
    // Only its own panel is closed: another device opened meanwhile stays open.
    setDetail((current) => (current === device.id ? undefined : current));
    // Out of the list at once; the reload that follows confirms it.
    setSnapshot((current) => ({ ...current, devices: current.devices.filter((each) => each.id !== device.id) }));
    // One line where the App says such things, gone by itself (owner, 2026-11-25).
    showToast(t('devices.signedOut.toast', { device: deviceName(t, device) }), 'success');
  }), [act, t, showToast]);

  const devicesRef = useLatestRef(devices);
  const openedRef = useLatestRef(opened);
  const confirmRef = useLatestRef(confirm);
  const snapshotRef = useLatestRef(snapshot);
  const hostRef = useLatestRef(host);
  const flowRef = useLatestRef(flow);
  const claimRequestRef = useLatestRef(claimRequest);
  const readsRef = useLatestRef(reads);
  const statusReadRef = useLatestRef(statusRead);
  const listReadRef = useLatestRef(listRead);
  const loadOlderRef = useLatestRef(loadOlder);

  const confirmed = useCallback(() => {
    const currentConfirm = confirmRef.current;
    const currentOpened = openedRef.current;
    if (currentConfirm === 'turn-off') return void switchRemoteAccess(false);
    if (currentConfirm === 'this-computer-only') return void restrictToThisComputer(true);
    if (currentConfirm === 'health-off' && currentOpened) {
      return void act(async () => { await api.revokeHealth(currentOpened.id); });
    }
    if (currentConfirm === 'health-clear') {
      if (snapshotRef.current.deviceClearAction !== 'health') {
        setConfirm(undefined);
        return undefined;
      }
      return void act(async () => {
        await api.clearHealth();
        setSnapshot((current) => ({
          ...current,
          healthHistory: false,
          unlinkedHealth: [],
          devices: current.devices.map((each) => ({
            ...each,
            functions: each.functions.filter((fn) => fn.kind !== 'health'),
          })),
        }));
        showToast(t('devices.health.clearedToast'), 'success');
      });
    }
    if (currentConfirm === 'storage-clear') {
      if (snapshotRef.current.deviceClearAction !== 'storage') {
        setConfirm(undefined);
        return undefined;
      }
      return void (async () => {
        setBusy(true);
        setProblem(undefined);
        try {
          await api.clearStorage();
          // After a successful whole-device Clear the backend transitions to `waiting` with
          // `device_clear_action: null` until the next start; drop both the Clear action and the
          // stale `unusable` storage notice immediately so no "Clear it" prompt lingers while
          // `load()` fetches the real server state (or if that read fails).
          setSnapshot((current) => ({
            ...current,
            healthHistory: false,
            unlinkedHealth: [],
            deviceStorage: undefined,
            deviceClearAction: null,
            devices: current.devices.map((each) => ({
              ...each,
              functions: each.functions.filter((fn) => fn.kind !== 'health'),
            })),
          }));
          showToast(t('devices.storage.clearedToast'), 'success');
        } catch (error) {
          if (error instanceof LostAnswer) setProblem('lost');
          else setProblem('storageClearFailed');
        } finally {
          if (alive.current) {
            setBusy(false);
            setConfirm(undefined);
          }
          await load();
        }
      })();
    }
    if (currentConfirm === 'remove-others' || currentConfirm === 'remove-all-remote') {
      return void act(async () => {
        const answer = await api.signOutOthers();
        // Only the devices the instance says it signed out leave at once: from afar that is the
        // viewer's own other devices, never someone else's, and never this one.
        const gone = new Set(answer.signedOut.flatMap((each) => (each.deviceId ? [each.deviceId] : [])));
        // The device in use stays even when a sibling sign-in on it was ended, and the computer itself too.
        setSnapshot((current) => ({ ...current, devices: current.devices.filter((each) => each.self || each.kind === 'host' || !gone.has(each.id)) }));
        // One line, whatever avibe.bot did; the sign-outs also appear in 最近活动.
        showToast(t('devices.signedOut.toastOthers'), 'success');
      });
    }
    if (typeof currentConfirm === 'object') {
      const { unlinkedHealth } = currentConfirm;
      return void act(async () => { await api.revokeUnlinkedHealth(unlinkedHealth); });
    }
    return undefined;
  }, [act, confirmRef, load, openedRef, restrictToThisComputer, showToast, snapshotRef, switchRemoteAccess, t]);

  const changeFunction = useCallback((deviceId: string, kind: FunctionKind, on: boolean) => {
    const device = devicesRef.current.find((each) => each.id === deviceId);
    const fn = device?.functions.find((each) => each.kind === kind);
    if (!device || !fn || kind === 'computerUse') return;
    if (kind === 'health') {
      // Health is only ever turned off here, and that deletes what it synced: it asks first.
      if (!on && functionOffNeedsConfirm(fn)) setConfirm('health-off');
      return;
    }
    void (async () => {
      setProblem(undefined);
      try {
        await api.setFunction(deviceId, kind, on);
      } catch (error) {
        if (error instanceof DevicesApiError && error.status === 409) setProblem('functionNeedsDevice');
        else failed(error);
      }
      await load();
    })();
  }, [devicesRef, failed, load]);

  const copy = useCallback((url: string) => {
    void copyTextToClipboard(url).then((ok) => { if (ok) showToast(t('common.copied'), 'success'); });
  }, [showToast, t]);

  const originalAccountFlag = (location.state as Record<string, unknown> | null)?.[NAME_WITH_ORIGINAL_ACCOUNT] === true;
  const unbindProp = useMemo(() => (
    snapshot.unbind?.state === 'unbinding'
      ? ({ state: 'unbinding' } as const)
      : snapshot.unbind?.state === 'unbound'
        ? ({
          state: 'done',
          host: snapshot.unbind.host,
          releaseAt: snapshot.unbind.releaseAt,
          holdDays: 30,
          // Binding as a new computer, of another account's Avibe: the name is that account's.
          originalAccount: originalAccountFlag || undefined,
        } as const)
        : undefined
  ), [originalAccountFlag, snapshot.unbind]);

  const handleTurnOn = useCallback(() => {
    // The Desktop binds in the shell's own claim dialog; this page reads the result when shown again.
    if (hasDesktopClient()) { claimRequestRef.current.request(); return; }
    setClaimIssue(undefined); void flowRef.current.start();
  }, [claimRequestRef, flowRef]);
  const handleCancelClaim = useCallback((id?: string) => { setClaimIssue(undefined); void flowRef.current.cancel(id); }, [flowRef]);
  const handleRemoteAccessChange = useCallback((on: boolean) => {
    if (!on && turnOffNeedsConfirm(devicesRef.current)) setConfirm('turn-off');
    else void switchRemoteAccess(on);
  }, [devicesRef, switchRemoteAccess]);
  const activityReadRef = useLatestRef(activityRead);
  const handleRetry = useCallback(() => {
    if (readsRef.current && statusReadRef.current !== 'known') setStatusRead('loading');
    if (listReadRef.current !== 'known') setListRead('loading');
    if (activityReadRef.current !== 'known') setActivityRead('loading');
    void load();
  }, [activityReadRef, listReadRef, load, readsRef, statusReadRef]);
  const handleCopyAddress = useCallback(() => { if (hostRef.current) copy(instanceUrl(hostRef.current)); }, [copy, hostRef]);
  const handleOpenAddress = useCallback(() => { if (hostRef.current) openLinkInNewContext(instanceUrl(hostRef.current), 'noopener,noreferrer'); }, [hostRef]);
  const handleOpenConnection = useCallback(() => go(CONNECTION_PATH), [go]);
  const handleOpenRebind = useCallback(() => go(`${CONNECTION_PATH}${CONNECTION_REBIND_HASH}`), [go]);
  const readHasOpenMailbox = useCallback(async (signal?: AbortSignal): Promise<boolean> => {
    if (!lettersEnabledRef.current) return false;
    try {
      const snapshot = await withApiDeadline(
        3_000,
        signal,
        (reqSignal) => defaultPartnerMailboxClient.listMailboxes(reqSignal),
      );
      if (isTransientUnavailable(snapshot.available, snapshot.reason)) return true;
      return hasAnyOpenMailbox(snapshot);
    } catch {
      return true;
    }
  }, [lettersEnabledRef]);
  const damagedSignInRef = useLatestRef(damagedSignIn);
  const handleSignInDamagedBinding = useCallback(() => { void damagedSignInRef.current.start(); }, [damagedSignInRef]);
  const handleOpenSignInAgain = useCallback(() => { damagedSignInRef.current.openAgain(); }, [damagedSignInRef]);
  const handleCancelSignIn = useCallback(() => { void damagedSignInRef.current.cancel(); }, [damagedSignInRef]);
  const handleClearDamagedBinding = useCallback(() => {
    if (damagedResetAbort.current) return;
    setDamagedResetBusy(true);
    damagedSignInRef.current.setRefusal(undefined);
    const controller = new AbortController();
    damagedResetAbort.current = controller;
    void (async () => {
      try {
        const [answer, hasOpenMailbox] = await Promise.all([
          api.previewDamagedReset().catch((err) => {
            controller.abort();
            throw err;
          }),
          readHasOpenMailbox(controller.signal),
        ]);
        if (!alive.current || damagedResetAbort.current !== controller) return;
        damagedResetConfirmation.current = answer.confirmationId;
        setDamagedResetDialog({
          kind: 'asNewLocal',
          healthConnected: answer.hasSyncedHealthData,
          hasOpenMailbox,
          damaged: true,
          canSignIn: true,
        });
      } catch (error) {
        if (alive.current && damagedResetAbort.current === controller) {
          damagedSignInRef.current.setRefusal(rebindRefusal(error instanceof DevicesApiError ? error.code : undefined));
        }
        void load();
      } finally {
        if (damagedResetAbort.current === controller) {
          damagedResetAbort.current = null;
          if (alive.current) setDamagedResetBusy(false);
        }
      }
    })();
  }, [damagedSignInRef, load, readHasOpenMailbox]);
  const instanceKindRef = useLatestRef(instanceKind);
  const handleConfirmClearDamagedBinding = useCallback(() => {
    const confirmation = damagedResetConfirmation.current;
    if (!confirmation) return;
    const oldHost = hostRef.current ?? undefined;
    const wasOrganization = instanceKindRef.current === 'organization';
    setDamagedResetBusy(true);
    void (async () => {
      try {
        const result = await api.damagedReset(confirmation);
        damagedResetConfirmation.current = null;
        if (result === 'unpaired') {
          reportRemoteAuthorizationState('changed');
          if (alive.current) {
            setCredentialsDamaged(false);
            setDamagedRebind(null);
            setDamagedResetDialog({ kind: 'resetDone', oldHost, ...(wasOrganization ? { organization: true } : {}) });
          }
        } else if (alive.current) {
          setDamagedResetDialog(undefined);
        }
      } catch (error) {
        if (alive.current) {
          setDamagedResetDialog(undefined);
          if (!(error instanceof LostAnswer)) {
            damagedSignInRef.current.setRefusal(rebindRefusal(error instanceof DevicesApiError ? error.code : undefined));
          }
        }
      } finally {
        if (alive.current) setDamagedResetBusy(false);
        await load();
      }
    })();
  }, [damagedSignInRef, hostRef, instanceKindRef, load]);
  const handleCloseClearDamagedBinding = useCallback(() => {
    damagedResetAbort.current?.abort();
    damagedResetAbort.current = null;
    damagedResetConfirmation.current = null;
    setDamagedResetBusy(false);
    setDamagedResetDialog(undefined);
  }, []);
  const handleDismissHealthReconnect = useCallback(() => setHealthReconnectNotice(false), []);
  const handleThisComputerOnly = useCallback(() => {
    // On the computer itself nothing is lost by it; from another device, that device is shut out.
    if (devicesRef.current.find((each) => each.kind === 'host')?.self) void restrictToThisComputer(false);
    else setConfirm('this-computer-only');
  }, [devicesRef, restrictToThisComputer]);
  const handleOpenDevice = useCallback((id: string) => setDetail(id), []);
  const handleCloseDevice = useCallback(() => { setDetail(undefined); setAnswering(null); }, []);
  const handleSignOutDevice = useCallback((id: string) => {
    const device = devicesRef.current.find((each) => each.id === id);
    if (!device) return;
    setDetail(id);
    void signOut(device);
  }, [devicesRef, signOut]);
  useEffect(() => {
    const again = () => void load();
    window.addEventListener(DEVICES_WAITING_EVENT, again);
    return () => window.removeEventListener(DEVICES_WAITING_EVENT, again);
  }, [load]);
  const handleGuardChange = useCallback((on: boolean) => {
    setGuardChange({ on, busy: true });
    void api.setGuard(on).then(
      async (known) => {
        await load();
        setGuardChange(on && known > 0 ? { on, justOn: { known } } : null);
      },
      async () => {
        // The change or only its answer was lost: how it stands is read, and `guard` says which.
        await load();
        setGuardChange({ on, failed: true });
      },
    );
  }, [load]);
  const handleDismissGuardNote = useCallback(() => setGuardChange(null), []);
  const handleAnswerWaiting = useCallback((id: string, yes: boolean) => {
    const device = devicesRef.current.find((each) => each.id === id);
    if (!device) return;
    setAnswering({ device, answer: 'busy' });
    void api.answerWaiting(id, yes).then(
      (state) => {
        // Refused, it stays open: what he should do next stands there.
        if (state === 'no' && detailRef.current === id) return setAnswering({ device, answer: 'no' });
        setAnswering(null);
        if (state === 'no') return showToast(t('devices.guard.card.keptOut'), 'success');
        setDetail((current) => (current === id ? undefined : current));
        const letIn = device.group === 'others' ? 'devices.guard.card.letInOther' : 'devices.guard.card.letIn';
        return showToast(t(state === 'yes' ? letIn : 'devices.guard.card.expired'), state === 'yes' ? 'success' : 'warning');
      },
      () => {
        setAnswering(null);
        showToast(t('devices.guard.card.failed'), 'error');
      },
    ).finally(() => void load());
  }, [detailRef, devicesRef, load, showToast, t]);
  // Between the press and its answer the switch stands where he put it; otherwise it shows what this Avibe last said.
  const guard = useMemo<GuardState | undefined>(() => {
    if (!snapshot.guard?.canChange) return undefined;
    const { on } = snapshot.guard;
    if (guardChange?.busy) return { on: guardChange.on, busy: true };
    const lost = guardChange?.failed === true;
    // It went through after all, and nobody said how many that are: whoever is signed in was confirmed with it.
    const known = lost && on && guardChange.on ? remoteDevices(snapshot.devices).filter((each) => !each.pushOnly).length : 0;
    return { on, failed: lost && guardChange.on !== on, justOn: on ? guardChange?.justOn ?? (known > 0 ? { known } : undefined) : undefined };
  }, [guardChange, snapshot.devices, snapshot.guard]);
  const { passkey, onMakePasskey, onRemovePasskey } = usePasskey({
    may: snapshot.guard?.canChange === true, on: snapshot.guard?.on, devices: remoteDevices(snapshot.devices).map((each) => each.id).sort().join(), remote,
  });
  const handleSignOutOthers = useCallback(
    () => setConfirm(snapshotRef.current.bulk === 'all_remote' ? 'remove-all-remote' : 'remove-others'),
    [snapshotRef],
  );
  const handleDisconnectHealth = useCallback((id: string) => setConfirm({ unlinkedHealth: id }), []);
  const handleClearHealth = useCallback(() => setConfirm('health-clear'), []);
  const handleClearStorage = useCallback(() => setConfirm('storage-clear'), []);
  const handleCancelConfirm = useCallback(() => setConfirm(undefined), []);
  const handleDismissNotice = useCallback(() => setProblem(undefined), []);
  const handleShowActivity = useCallback(() => go(DEVICES_ACTIVITY_PATH), [go]);
  const handleMoreActivity = useCallback(() => { void loadOlderRef.current(); }, [loadOlderRef]);
  const handleAddDevice = useCallback(
    () => setAdd(snapshotRef.current.deviceStorage?.state === 'unusable' ? 'computer' : 'iphone'),
    [snapshotRef],
  );
  const handleCloseAdd = useCallback(() => setAdd(undefined), []);
  const handleOpenDownloads = useCallback(() => openLinkInNewContext(AVIBE_DOWNLOAD_URL, 'noopener,noreferrer'), []);
  const handleBack = useCallback(() => go(DEVICES_PATH), [go]);

  const unbindReleaseAt = unbindProp?.state === 'done' ? unbindProp.releaseAt : undefined;
  const timeDisplayKey = useMemo(() => {
    const base = computeDevicesTimeDisplayKey(devices, activity, snapshot.unlinkedHealth, now, Boolean(measurement.result));
    const unbindPast = unbindReleaseAt && Date.parse(unbindReleaseAt) <= now ? '1' : '0';
    return `${base}|${unbindPast}`;
  }, [activity, devices, measurement.result, now, snapshot.unlinkedHealth, unbindReleaseAt]);

  // Reserve the route band skeleton inside ReachCard only while reach is on and at least one of
  // the two inputs (native path read, pageVia) has not answered yet, bounded to 3 s so a route
  // that stays unknown or null always falls back to the plain layout instead of sticking forever.
  const awaitingRouteAnswers = hasNativePathReported
    && !closed
    && reach.state === 'on'
    && !thisDeviceRoute
    && !(nativePathSettled && pageVia !== null);
  const [routePendingExpired, setRoutePendingExpired] = useState(false);
  useEffect(() => {
    if (!awaitingRouteAnswers) return undefined;
    const timer = window.setTimeout(() => {
      setRoutePendingExpired(true);
    }, 3_000);
    return () => {
      window.clearTimeout(timer);
      setRoutePendingExpired(false);
    };
  }, [awaitingRouteAnswers]);
  const thisDeviceRoutePending = awaitingRouteAnswers && !routePendingExpired;

  return (
    <MemoDevicesPageView
      timeDisplayKey={timeDisplayKey}
      reach={reach}
      ownAvibes={ownAvibes}
      thisDeviceRoute={thisDeviceRoute}
      thisDeviceRoutePending={thisDeviceRoutePending}
      thisDeviceMeasure={thisDeviceMeasure}
      devices={devices}
      list={listRead === 'known' ? undefined : listRead}
      activity={activity}
      activityRead={activityRead === 'known' ? undefined : activityRead}
      viewer={owner ? 'owner' : 'member'}
      operate={operate}
      optimize={operate ? stableOptimize : undefined}
      onOptimizeRoute={optimizeRoute}
      onMeasureRoute={handleMeasureRoute}
      viewerAccount={selfAccount}
      bulk={snapshot.bulk}
      unlinkedHealth={snapshot.unlinkedHealth}
      healthHistory={snapshot.healthHistory}
      unrecognizedChange={unrecognizedChange}
      tunnelRenewedElsewhere={snapshot.tunnelRenewedElsewhere}
      remote={remote}
      organization={instanceKind === 'organization'}
      // 「解除绑定」 as the instance reports it: running, or done, with the name it had and its day
      // (30 days where the instance gives none).
      unbind={unbindProp}
      now={now}
      proxyAccess={snapshot.proxyAccess}
      deviceChannelWait={snapshot.deviceChannelWait}
      deviceChannelRestart={snapshot.deviceChannelRestart}
      deviceStorage={snapshot.deviceStorage}
      deviceClearAction={snapshot.deviceClearAction}
      rebindOffered={rebindOffered}
      problem={problem}
      detail={detail}
      confirm={confirm}
      busy={busy || switching}
      damagedResetDialog={damagedResetDialog}
      damagedResetBusy={damagedResetBusy}
      healthReconnectNotice={healthReconnectNotice}
      claimDone={claimDone}
      add={add}
      view={location.pathname.replace(/\/+$/, '') === DEVICES_ACTIVITY_PATH ? 'activity' : 'page'}
      onTurnOn={handleTurnOn}
      onCancelClaim={handleCancelClaim}
      onRemoteAccessChange={handleRemoteAccessChange}
      onRetry={handleRetry}
      onCopyAddress={handleCopyAddress}
      onOpenAddress={handleOpenAddress}
      onOpenConnection={handleOpenConnection}
      onOpenRebind={handleOpenRebind}
      onSignInDamagedBinding={handleSignInDamagedBinding}
      onOpenSignInAgain={handleOpenSignInAgain}
      onCancelSignIn={handleCancelSignIn}
      onClearDamagedBinding={handleClearDamagedBinding}
      onConfirmClearDamagedBinding={handleConfirmClearDamagedBinding}
      onCloseClearDamagedBinding={handleCloseClearDamagedBinding}
      onDismissHealthReconnect={handleDismissHealthReconnect}
      onCloseClaimDone={handleCloseClaimDone}
      onThisComputerOnly={handleThisComputerOnly}
      onOpenDevice={handleOpenDevice}
      onCloseDevice={handleCloseDevice}
      onFunctionChange={changeFunction}
      onSignOutDevice={handleSignOutDevice}
      guard={guard}
      passkey={passkey}
      onMakePasskey={onMakePasskey}
      onRemovePasskey={onRemovePasskey}
      answering={answering ?? undefined}
      guardOn={snapshot.guard?.on}
      onGuardChange={handleGuardChange}
      onDismissGuardNote={handleDismissGuardNote}
      onAnswerWaiting={handleAnswerWaiting}
      onSignOutOthers={handleSignOutOthers}
      onDisconnectHealth={handleDisconnectHealth}
      onClearHealth={handleClearHealth}
      onClearStorage={handleClearStorage}
      onConfirm={confirmed}
      onCancelConfirm={handleCancelConfirm}
      onDismissNotice={handleDismissNotice}
      onShowActivity={handleShowActivity}
      moreActivity={nextCursor ? (loadingOlder ? 'loading' : 'available') : undefined}
      onMoreActivity={handleMoreActivity}
      onAddDevice={handleAddDevice}
      onAddKindChange={setAdd}
      onCloseAdd={handleCloseAdd}
      onOpenDownloads={handleOpenDownloads}
      onCopyLink={copy}
      onBack={handleBack}
    />
  );
}

export default DevicesPage;
