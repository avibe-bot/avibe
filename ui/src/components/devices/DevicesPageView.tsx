// Settings · Devices (ui/design: settings/devices/*): the one page for remote access, the devices
// that reach this Avibe, what each offers, and recent activity. Three layers: how this Avibe is
// reached (set once), the devices (one row each, a detail with its functions and one way out), and
// recent activity. No pairing key anywhere: remote access uses the sign-in at avibe.bot.
// A view: props only. `DevicesPage` reads the APIs, maps them onto `./types`, and passes handlers.
import { Fragment, useState, type ReactNode } from 'react';
import {
  AlarmClock, Bell, ChevronRight, Copy, Download, ExternalLink, Globe, HeartPulse, Laptop, LoaderCircle,
  LogOut, Monitor, MonitorCog, MonitorSmartphone, Plus, RefreshCw, Smartphone, TriangleAlert,
} from 'lucide-react';
import { QRCodeSVG } from 'qrcode.react';
import { Trans, useTranslation } from 'react-i18next';
import type { TFunction } from 'i18next';

import type { TranslationKey } from '@/i18n/types';
import { SettingsPageShell } from '../settings/SettingsPageShell';
import { SettingsPanel, ToggleSwitch } from '../settings/SettingsPrimitives';
import { StatusDot } from '../SidebarStatusRow';
import { Badge } from '../ui/badge';
import { Button } from '../ui/button';
import { Dialog, DialogContent, DialogDescription, DialogHeader, DialogTitle } from '../ui/dialog';
import { KeptTail } from '../ui/kept-tail';
import { DEVICE_STORAGE_WAITING_KEY } from '@/lib/restartAvibeSentence';
import { RestartAvibeSentence } from '../RestartAvibeSentence';
import { SegmentedRadio } from '../ui/segmented';
import { OpenNewAddress } from './OpenNewAddress';
import { clientText, connectionText, deviceName, deviceTime, healthText, joinParts, longDay, recordFrom, recordSeen, signedInText, timeParts, unrecognized, upperFirst } from './format';
import { AfterNo, GuardRow, KnockAnswers, PasskeyRow } from './NewDevice';
import { BackToDevices, Confirm, IconTile, Notice, OptimizeRow } from './parts';
import { ClaimDoneDialog } from './ClaimDoneDialog';
import { RebindDialogs } from './RebindViews';
import { ThisDeviceRouteBand, ThisDeviceRouteSkeleton } from './ThisDeviceRouteBand';
import { SUPPORT_EMAIL } from '@/lib/support';
import { claimProblemText, rebindRefusalText, unbindNameKeptText } from './texts';
import { sanitizeDeviceChannelWaitLabel } from './wire';
import {
  desktopTooOld, recordYes,
  RECENT_ACTIVITY_LIMIT, TESTFLIGHT_INVITE_URL, activityText, functionControl, instanceUrl, lockedOutCount,
  newestFirst, othersSignedIn, remoteDevices,
} from './rules';
import type { DirectMeasurement } from '@/lib/nativeDirectMeasure';
import { measureLegMatchesUsing } from '@/lib/remoteAccessDirect';
import type {
  AddKind, ClaimDone, Device, DeviceActivity, DeviceChannelWait, DeviceClearAction, DeviceConnection, DeviceFunction, DevicesConfirm, DeviceStorageState, FunctionKind, GuardState, PasskeyWay, OptimizeState, ProxyAccess, Reach, RebindDialog,
  ThisDeviceMeasure, ThisDeviceRoute, UnlinkedHealth, WaitingAnswer,
} from './types';

const functionKeys = {
  notifications: 'devices.capability.notifications',
  health: 'devices.capability.health',
  schedule: 'devices.capability.schedule',
  computerUse: 'devices.capability.computerUse',
} as const satisfies Record<FunctionKind, TranslationKey>;
const functionIcon = { notifications: Bell, health: HeartPulse, schedule: AlarmClock, computerUse: MonitorCog } as const;
const deviceIcon = { host: Laptop, iphone: Smartphone, desktop: Monitor, browser: Globe, other: MonitorSmartphone } as const;

export type DevicesPageActions = {
  onTurnOn?: () => void;
  /** Cancel the open claim: this page's own, or by its id the one another tab of this computer left. */
  onCancelClaim?: (claimId?: string) => void;
  onRemoteAccessChange?: (on: boolean) => void;
  onRetry?: () => void;
  onCopyAddress?: () => void;
  onOpenAddress?: () => void;
  onOpenConnection?: () => void;
  onOptimizeRoute?: () => void;
  /** Run or re-run this device's in-place speed test (`direct.measure`). */
  onMeasureRoute?: () => void;
  /** To the bind-again row of the connection page. */
  onOpenRebind?: () => void;
  /** Sign-in recovery for a damaged binding (`can_sign_in: true`). */
  onSignInDamagedBinding?: () => void;
  onOpenSignInAgain?: () => void;
  onCancelSignIn?: () => void;
  /** Small clearing link below the damaged sign-in row: opens the existing local-clear confirmation. */
  onClearDamagedBinding?: () => void;
  onConfirmClearDamagedBinding?: () => void;
  onCloseClearDamagedBinding?: () => void;
  onDismissHealthReconnect?: () => void;
  onCloseClaimDone?: () => void;
  /** 「只允许这台电脑」 under the computer's row: asked first when pressed from another device. */
  onThisComputerOnly?: () => void;
  onOpenDevice?: (id: string) => void;
  onCloseDevice?: () => void;
  onFunctionChange?: (deviceId: string, kind: FunctionKind, on: boolean) => void;
  onSignOutDevice?: (id: string) => void;
  onSignOutOthers?: () => void;
  onDisconnectHealth?: (id: string) => void;
  onClearHealth?: () => void;
  onClearStorage?: () => void;
  onConfirm?: () => void;
  onCancelConfirm?: () => void;
  onDismissNotice?: () => void;
  onShowActivity?: () => void;
  /** Read the next page of older activity. */
  onMoreActivity?: () => void;
  onAddDevice?: () => void;
  onAddKindChange?: (kind: AddKind) => void;
  onCloseAdd?: () => void;
  onOpenDownloads?: () => void;
  /** Copy the add-a-device link (the same address as its code). */
  onCopyLink?: (url: string) => void;
  /** Back from the activity list to the page. */
  onBack?: () => void;
  /** 「新设备需要我确认」, the lines after turning it on, and the answer to a device that waits. */
  onGuardChange?: (on: boolean) => void;
  onDismissGuardNote?: () => void;
  /** His passkey made or touched again, at the switch or from the row, and taken away. */
  onMakePasskey?: () => void;
  onRemovePasskey?: () => void;
  onAnswerWaiting?: (deviceId: string, yes: boolean) => void;
};

export type DevicesPageViewProps = DevicesPageActions & {
  reach: Reach;
  /** This device's live route from the native shell (App or Desktop remote window); absent in a plain browser. */
  thisDeviceRoute?: ThisDeviceRoute | null;
  /** Native shell (`direct` >= 3) detected while live path / `pageVia` has not arrived yet: reserve band shape (no pop-in). */
  thisDeviceRoutePending?: boolean;
  /** In-place speed-test state for this device (`direct.measure`); absent when not in a native shell. */
  thisDeviceMeasure?: ThisDeviceMeasure;
  devices: Device[];
  activity?: DeviceActivity[];
  /** The activity list as read: being read for the first time, or not readable. Absent once read. */
  activityRead?: 'loading' | 'unknown';
  /** The activity list has older entries the instance still keeps: offered, or being read. */
  moreActivity?: 'available' | 'loading';
  /** The device list as read: being read for the first time, or not readable. Absent once read. */
  list?: 'loading' | 'unknown';
  /** A member of a shared instance sees only their own devices and nothing of the owner's. */
  viewer?: 'owner' | 'member';
  /** The viewer is a member who may operate the instance: they keep the remote-access switch,
   *  connection settings and 「优化线路」. Binding, the domain, host LAN and other people's devices
   *  stay the owner's. */
  operate?: boolean;
  optimize?: OptimizeState;
  /** The account the person looking is signed in as, when the page knows it. */
  viewerAccount?: string;
  /** What signing out in bulk covers here: the viewer's other devices, or, at the computer itself,
   *  every remote device. Null: nothing to sign out in bulk. */
  bulk?: 'other_sessions' | 'all_remote' | null;
  unlinkedHealth?: UnlinkedHealth[];
  /** Current clock epoch ms for checking whether a stored unbind receipt's release day has passed. */
  now?: number;
  /** Whether synced Health history is kept on this Avibe: boolean when read, `null` when the read
   *  failed (clearing is still available), omitted when clearing is unavailable. */
  healthHistory?: boolean | null;
  /** The address was changed somewhere else, with this computer's device key. */
  unrecognizedChange?: { hostname: string };
  /** Another copy of this Avibe took over tunnel renewal (`tunnel_renewed_elsewhere`, owner only). */
  tunnelRenewedElsewhere?: boolean;
  /** The session comes from elsewhere (a phone or another computer), not the computer running Avibe. */
  remote?: boolean;
  /** This Avibe belongs to an organization workspace, where binding again goes through the terminal. */
  organization?: boolean;
  /** 「解除绑定」 as the Devices page says it: running (it continues by itself), or just done, with
   *  the name it had and how long that stays the account's. */
  unbind?: { state: 'unbinding' } | {
    state: 'done'; host?: string; releaseAt?: string; holdDays?: number;
    /** The name stays with the account the Avibe was (binding as a new computer, of another
     *  account's Avibe), not "your account". */
    originalAccount?: boolean;
  };
  /** This instance has binding again (the row on 「连接方式」 and `vibe remote rebind`). On a build
   *  before it, no sentence points there. */
  rebindOffered?: boolean;
  /** Something this page asked for did not happen, or its answer never arrived. `offFromAfar`:
   *  remote access was turned off from this remote device and no answer came back, which is what
   *  turning it off does. */
  problem?: 'functionNeedsDevice' | 'failed' | 'storageClearFailed' | 'gone' | 'lost' | 'offFromAfar' | 'closedFromAfar' | 'restrictedFromAfar';
  /** The Owner only: origins an operator's declared reverse proxy lets in without a sign-in. */
  proxyAccess?: ProxyAccess;
  /** Present only while device features have waited >60 s on another program (`device_channel_wait`). */
  deviceChannelWait?: DeviceChannelWait;
  /** A quiet home left unmoved at its start: one line above the add-a-device steps says to restart once. */
  deviceChannelRestart?: boolean;
  /** Optional device-storage state (`device_storage` of `GET /api/devices`). */
  deviceStorage?: DeviceStorageState;
  /** Clear control authorized by the instance (`device_clear_action` of `GET /api/devices`). */
  deviceClearAction?: DeviceClearAction | null;
  /** His other Avibes in 「我的实例」. They came in while remote access was on and stay when it goes off, so whoever turns
   *  it off after a scare reads it: in the dialog, and under the switch for as long as it is off. */
  ownAvibes?: readonly string[];
  /** The device whose detail is open. */
  detail?: string;
  /** A way out was pressed and something would be lost: the confirmation. */
  confirm?: DevicesConfirm;
  /** A confirmed action is being carried out. */
  busy?: boolean;
  /** Open damaged-binding clearing dialog (`asNewLocal` / `resetDone`) started from Devices. */
  damagedResetDialog?: RebindDialog;
  /** Clearing preview or commit in flight. */
  damagedResetBusy?: boolean;
  /** Shown once after damaged-binding sign-in succeeded with `health_reconnect: true`. */
  healthReconnectNotice?: boolean;
  /** Just back from avibe.bot with more than a new address of one's own: said once. */
  claimDone?: ClaimDone;
  /** The full activity list in place of the page. */
  view?: 'page' | 'activity';
  /** 「添加设备」 on one of its tabs: inline while this computer is the only device, else a dialog. */
  add?: AddKind;
  /** What a design frame proposes inside these shipped surfaces (`ui/design`); the product passes none. */
  proposal?: DevicesProposal;
  /** 「新设备需要我确认」, for whoever may turn it. */
  guard?: GuardState;
  /** Whether it is on, for everybody: what signing a device out means follows from it. */
  guardOn?: boolean;
  /** His passkey as a way to confirm, for the owner. Absent where there is no such way (an organisation's Avibe). */
  passkey?: PasskeyWay;
  /** The waiting device answered in its detail a moment ago. */
  answering?: WaitingAnswer;
};

/** Content a design frame draws inside the shipped detail and 「添加设备」 so a proposal is reviewed
 *  in the real surface rather than a redrawn copy (ui/design: browser-extension/settings/*). */
export type DevicesProposal = {
  /** Rows after the open detail's functions, in the same section. */
  detailFunctions?: ReactNode;
  /** One more 「添加设备」 option, shown selected with its own body in place of the code and steps. */
  addOption?: { id: string; label: string; body: ReactNode };
};

const noop = () => undefined;

const problemKeys = {
  functionNeedsDevice: 'devices.problem.functionNeedsDevice',
  failed: 'devices.problem.failed',
  storageClearFailed: 'devices.problem.storageClearFailed',
  gone: 'devices.problem.gone',
  lost: 'devices.problem.lost',
  offFromAfar: 'devices.problem.offFromAfar',
  closedFromAfar: 'devices.problem.closedFromAfar',
  restrictedFromAfar: 'devices.problem.restrictedFromAfar',
} as const satisfies Record<NonNullable<DevicesPageViewProps['problem']>, TranslationKey>;

const healthSyncedKeys = {
  today: 'devices.capability.healthSyncedToday',
  yesterday: 'devices.capability.healthSyncedYesterday',
  other: 'devices.capability.healthSyncedDated',
} as const satisfies Record<NonNullable<ReturnType<typeof timeParts>>['day'], TranslationKey>;

const ownAvibesStay = (t: TFunction, avibes: readonly string[] = [], owner = true): string | null => {
  const [first, second] = avibes;
  if (!first) return null;
  const named = !second
    ? first
    : avibes.length === 2
      ? t('devices.ownAvibes.two', { first, second })
      : t('devices.ownAvibes.more', { first, second, count: avibes.length, rest: avibes.length - 2 });
  return t(owner ? 'devices.ownAvibes.stay' : 'devices.ownAvibes.stayManager', { avibes: named });
};

/** Layer 1: how this Avibe is reached. Set once, so it is compact once it is on. */
function ReachCard({ reach, thisDeviceRoute, thisDeviceRoutePending = false, thisDeviceMeasure, selfKind = 'desktop', operate = false, optimize, terminal = true, ownStay, guard, passkey, desktopFirst, actions }: {
  reach: Reach;
  /** The second gate, under the first. */
  guard?: GuardState;
  /** His passkey as a way to confirm a new device where nothing else is at hand: a line under the second gate. */
  passkey?: PasskeyWay;
  /** One of his Desktop apps has to be updated before it can come in while the switch for new devices is on. */
  desktopFirst?: boolean;
  /** Under the switch while it is off. */
  ownStay?: string | null;
  thisDeviceRoute?: ThisDeviceRoute | null;
  thisDeviceRoutePending?: boolean;
  thisDeviceMeasure?: ThisDeviceMeasure;
  selfKind?: 'desktop' | 'phone';
  /** The terminal's way of binding exists on this instance. */
  terminal?: boolean;
  /** A member who may operate the instance: the switch, connection settings and 「优化线路」, nothing owner-only. */
  operate?: boolean;
  optimize?: OptimizeState;
  actions: DevicesPageActions;
}) {
  const { t } = useTranslation();
  const offBadge = <Badge variant="secondary">{t('devices.reach.off')}</Badge>;
  if (reach.state === 'unknown') {
    return (
      <SettingsPanel title={t('devices.reach.title')}>
        <div role="alert" className="flex flex-col gap-3 px-5 py-4 md:flex-row md:items-center md:justify-between">
          <p className="text-[12px] leading-relaxed text-foreground">{t('devices.reach.unknown')}</p>
          <Button variant="secondary" size="xs" onClick={actions.onRetry}><RefreshCw />{t('common.retry')}</Button>
        </div>
      </SettingsPanel>
    );
  }
  if (reach.state === 'moved') return <OpenNewAddress host={reach.host} onCopy={actions.onCopyLink} />;
  if (reach.state === 'loading') {
    return (
      <SettingsPanel title={t('devices.reach.title')}>
        <div role="status" className="flex items-center gap-2.5 px-5 py-4 text-[13px] text-muted">
          <LoaderCircle className="size-4 motion-safe:animate-spin" />
          {t('common.loading')}
        </div>
      </SettingsPanel>
    );
  }
  if (reach.state === 'starting') {
    return (
      <SettingsPanel title={t('devices.reach.title')} description={t('devices.reach.lead')}>
        <div className="flex items-center gap-3 px-5 py-4">
          <div role="status" className="flex min-w-0 flex-1 items-center gap-2.5 text-[13px] text-foreground">
            <LoaderCircle className="size-4 shrink-0 text-muted motion-safe:animate-spin" />
            {t(reach.retrying ? 'devices.reach.retrying' : reach.waiting ? 'devices.reach.waiting' : 'devices.reach.starting')}
          </div>
          {(reach.waiting || reach.retrying) && <Button variant="ghost" size="xs" disabled={reach.busy} onClick={() => actions.onCancelClaim?.()}>{t('common.cancel')}</Button>}
        </div>
      </SettingsPanel>
    );
  }
  if (reach.state === 'off' && reach.surface === 'browser') {
    const { problem } = reach;
    // An address that cannot start a claim, or an organization's Avibe, has no button to press.
    const noAction = problem?.code === 'link_required' || problem?.code === 'organization';
    return (
      <SettingsPanel title={t('devices.reach.title')} description={t('devices.reach.lead')} actions={offBadge}>
        {!noAction && (
          <div className="flex flex-col gap-3 px-5 py-4 md:flex-row md:items-center">
            <Button variant="brand" disabled={reach.busy} onClick={actions.onTurnOn}>
              {reach.busy && <LoaderCircle className="motion-safe:animate-spin" />}
              {t('devices.reach.turnOn')}
            </Button>
            <p className="text-[12px] leading-relaxed text-muted"><KeptTail text={t('devices.reach.firstTime')} /></p>
          </div>
        )}
        {problem && (
          <div role="alert" className="flex flex-col gap-2 border-t border-border px-5 py-3 md:flex-row md:items-center md:justify-between">
            <p className={`text-[12px] leading-relaxed ${noAction ? 'text-foreground' : 'text-destructive-ink'}`}>
              <KeptTail text={claimProblemText(t, problem, terminal)} />
            </p>
            {problem.code === 'claim_in_progress' && problem.claimId && (
              <Button variant="secondary" size="xs" className="shrink-0" onClick={() => actions.onCancelClaim?.(problem.claimId)}>
                {t('devices.claim.cancelOther')}
              </Button>
            )}
          </div>
        )}
      </SettingsPanel>
    );
  }
  if (reach.state === 'off') {
    return (
      <SettingsPanel title={t('devices.reach.title')} description={t('devices.reach.lead')} actions={offBadge}>
        {/* ui/design: desktop/bind-home/devices-off. The dialog is the shell's own (sign-in, name). */}
        <div className="flex flex-col gap-3 px-5 py-4 md:flex-row md:items-center">
          <Button variant="brand" disabled={reach.busy} onClick={actions.onTurnOn}>{t('devices.reach.turnOn')}</Button>
          <p className="text-[12px] leading-relaxed text-muted"><KeptTail text={t('devices.reach.desktopHint')} /></p>
        </div>
        {reach.refused && (
          <p role="alert" className="border-t border-border px-5 py-3 text-[12px] leading-relaxed text-destructive-ink">
            <KeptTail text={t('devices.reach.dialogNotOpened')} />
          </p>
        )}
      </SettingsPanel>
    );
  }
  if (reach.state === 'refused') {
    return (
      <SettingsPanel>
        {/* ui/design: settings/devices/binding-refused */}
        <div className="flex flex-col gap-3 px-5 py-4 md:flex-row md:items-center md:gap-3.5">
          <div className="flex min-w-0 flex-1 items-center gap-3.5">
            <IconTile tone="plain"><Globe size={18} /></IconTile>
            <div className="min-w-0 flex-1">
              <div className="break-all font-mono text-[14px] font-semibold text-foreground md:truncate">{reach.host}</div>
              {reach.account && (
                <div className="mt-0.5 truncate text-[11px] leading-relaxed text-muted">{reach.account}</div>
              )}
            </div>
          </div>
        </div>
        <div
          role="alert"
          className="flex flex-col gap-3 border-t border-destructive/25 bg-destructive/[0.07] px-5 py-3.5 md:flex-row md:items-center md:gap-4"
        >
          <div className="flex min-w-0 flex-1 items-start gap-3.5">
            <span className="flex w-9 shrink-0 justify-center pt-0.5 text-destructive-ink [&_svg]:size-4"><TriangleAlert /></span>
            <p className="min-w-0 flex-1 max-w-2xl text-pretty text-[12px] leading-relaxed text-foreground">
              <KeptTail text={t('devices.reach.refused')} />
            </p>
          </div>
          <div className="shrink-0 max-md:pl-[50px]">
            <Button type="button" variant="secondary" size="sm" onClick={actions.onOpenRebind ?? actions.onOpenConnection}>
              {t('devices.rebind.action')}
            </Button>
          </div>
        </div>
        <button
          type="button"
          onClick={actions.onOpenConnection}
          className="flex items-center justify-between border-t border-border px-5 py-2.5 text-left text-[12px] text-muted transition-colors hover:bg-field/60 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-ring"
        >
          <span>{t('devices.reach.connection')}</span>
          <ChevronRight className="size-4" />
        </button>
      </SettingsPanel>
    );
  }
  const on = reach.state === 'on';
  const damaged = reach.damaged === true;
  const down = on && reach.tunnel === 'down';
  // The switch is on: what the line asks for begins with turning it off.
  const stuck = reach.state === 'paused' && reach.stuck === true;
  const showRouteBand = on && Boolean(thisDeviceRoute);
  const showRouteSkeleton = on && !thisDeviceRoute && thisDeviceRoutePending;
  const hasNativeRouteSlot = showRouteBand || showRouteSkeleton;
  const onDirectOrRelay = showRouteBand && thisDeviceRoute?.using.kind !== 'tunnel';
  const status = reach.state === 'paused'
    ? t(stuck ? 'devices.reach.stuck' : 'devices.reach.paused')
    : down
      ? t('devices.reach.down')
      : reach.tunnel === 'unknown'
        ? t('devices.reach.tunnelUnknown')
        : reach.tunnel === 'connecting'
          ? t('devices.reach.connecting')
          : joinParts(t, [
            t(reach.tunnel === 'slow' ? 'devices.reach.slow'
              : reach.tunnel === 'unsteady' ? 'devices.reach.unsteady'
                : reach.tunnel === 'optimizing' ? 'devices.reach.optimizing'
                  : reach.tunnel === 'connected' ? 'devices.reach.connected' : 'devices.reach.good'),
            !hasNativeRouteSlot && reach.ms ? t('remoteAccess.direct.legMs', { ms: reach.ms }) : null,
            !onDirectOrRelay && !showRouteSkeleton && reach.direct ? t('devices.reach.directOn') : null,
          ]);
  return (
    <SettingsPanel>
      {/* On a narrow screen the whole domain comes first; its buttons and the switch take the next line. */}
      <div className="flex flex-col gap-3 px-5 py-4 md:flex-row md:items-center md:gap-3.5">
        <div className="flex min-w-0 flex-1 items-center gap-3.5">
          <IconTile tone={on && !down && !damaged ? 'on' : 'plain'}><Globe size={18} /></IconTile>
          <div className="min-w-0 flex-1">
            <div className={`break-all font-mono text-[14px] font-semibold md:truncate ${reach.state === 'paused' && !damaged && !stuck ? 'text-muted' : 'text-foreground'}`}>{reach.host}</div>
            <div
              className={hasNativeRouteSlot
                ? 'mt-0.5 flex min-w-0 flex-wrap items-center gap-x-1.5 text-[11px] leading-relaxed text-muted'
                : 'mt-0.5 flex min-w-0 flex-col gap-x-1.5 text-[11px] leading-relaxed text-muted md:flex-row md:items-center'}
            >
              {reach.account && <span className="truncate">{reach.account}</span>}
              {reach.account && <span aria-hidden className={hasNativeRouteSlot ? undefined : 'max-md:hidden'}>{t('devices.dot')}</span>}
              {damaged
                ? <span className="text-destructive-ink">{t('devices.reach.held.statusDamaged')}</span>
                : <span className={down || stuck || (on && (reach.tunnel === 'slow' || reach.tunnel === 'unsteady')) ? 'text-gold-ink' : undefined}>{status}</span>}
            </div>
          </div>
        </div>
        <div className="flex items-center gap-1.5 max-md:pl-[50px] md:shrink-0">
          {on && !damaged && (
            <>
              <Button variant="ghost" size="2xs" aria-label={t('devices.reach.copyAddress')} onClick={actions.onCopyAddress}><Copy /></Button>
              <Button variant="ghost" size="2xs" aria-label={t('devices.reach.openAddress')} onClick={actions.onOpenAddress}><ExternalLink /></Button>
            </>
          )}
          {down && !damaged && <Button variant="secondary" size="xs" onClick={actions.onRetry}><RefreshCw />{t('common.retry')}</Button>}
          <span className="ml-auto pl-2 text-[12px] text-muted md:ml-1">{t('devices.reach.title')}</span>
          <ToggleSwitch
            enabled={on || stuck}
            disabled={reach.busy || (damaged && !on)}
            onClick={() => actions.onRemoteAccessChange?.(!(on || stuck))}
            label={t('devices.reach.title')}
          />
        </div>
      </div>
      {reach.state === 'paused' && !damaged && !stuck && ownStay ? (
        <p data-own-avibes-stay="" className="border-t border-border px-5 py-3 text-[12px] leading-relaxed text-muted">{ownStay}</p>
      ) : null}
      {showRouteBand && thisDeviceRoute && (
        <ThisDeviceRouteBand route={thisDeviceRoute} measure={thisDeviceMeasure} selfKind={selfKind} onMeasure={actions.onMeasureRoute} />
      )}
      {showRouteSkeleton && <ThisDeviceRouteSkeleton selfKind={selfKind} />}
      {/* ui/design: remote-access/avault-recovery/card-damaged* */}
      {damaged && reach.damagedSignIn && (() => {
        const signIn = reach.damagedSignIn;
        const waiting = signIn.phase === 'waiting' || signIn.phase === 'retrying' || signIn.phase === 'cancelling';
        const finishing = signIn.phase === 'finishing';
        const idleOrStarting = signIn.phase === 'idle' || signIn.phase === 'starting';
        return (
          <div
            role="alert"
            className="flex flex-col gap-2.5 border-t border-destructive/25 bg-destructive/[0.07] px-5 py-3.5"
          >
            <div className="flex flex-col gap-3 md:flex-row md:items-center md:gap-4">
              <div className="flex min-w-0 flex-1 items-start gap-3.5">
                <span className="flex w-9 shrink-0 justify-center pt-0.5 text-destructive-ink [&_svg]:size-4"><TriangleAlert /></span>
                <div className="min-w-0 flex-1">
                  <div className="text-[13px] font-medium text-foreground">{t('devices.reach.held.signInLead')}</div>
                  <p className="mt-0.5 max-w-2xl text-pretty text-[12px] leading-relaxed text-muted">
                    {t(reach.organization ? 'devices.reach.held.signInBodyOrganization' : 'devices.reach.held.signInBody')}
                  </p>
                  {(waiting || finishing) && (
                    <div role="status" className="mt-2 flex items-center gap-2 text-[12px] leading-relaxed text-foreground">
                      <LoaderCircle className="size-3.5 shrink-0 text-muted motion-safe:animate-spin" />
                      <span>
                        {t(finishing
                          ? 'devices.reach.held.signInFinishing'
                          : signIn.phase === 'retrying' ? 'devices.reach.retrying' : 'devices.reach.waiting')}
                      </span>
                    </div>
                  )}
                  {signIn.phase === 'idle' && signIn.refusal && (
                    <p role="alert" className="mt-2 text-[12px] leading-relaxed text-destructive-ink">
                      <KeptTail text={rebindRefusalText(t, signIn.refusal)} />
                    </p>
                  )}
                </div>
              </div>
              {idleOrStarting && (
                <div className="shrink-0 max-md:pl-[50px]">
                  <Button
                    type="button"
                    variant="default"
                    size="sm"
                    disabled={signIn.phase === 'starting' || signIn.clearing}
                    onClick={actions.onSignInDamagedBinding}
                  >
                    {signIn.phase === 'starting' && <LoaderCircle className="motion-safe:animate-spin" />}
                    {t('devices.reach.held.signInAction')}
                  </Button>
                </div>
              )}
              {waiting && (
                <div className="flex shrink-0 flex-wrap items-center gap-2 max-md:pl-[50px]">
                  {signIn.userUrl && (
                    <Button type="button" variant="secondary" size="xs" onClick={actions.onOpenSignInAgain}>
                      <ExternalLink />{t('devices.reach.held.signInOpenAgain')}
                    </Button>
                  )}
                  <Button
                    type="button"
                    variant="ghost"
                    size="xs"
                    disabled={signIn.phase === 'cancelling'}
                    onClick={actions.onCancelSignIn}
                  >
                    {t('common.cancel')}
                  </Button>
                </div>
              )}
            </div>
            {idleOrStarting && (
              <div className="pl-[50px]">
                <button
                  type="button"
                  disabled={signIn.phase === 'starting' || signIn.clearing}
                  onClick={actions.onClearDamagedBinding}
                  className="inline-block rounded-sm py-0.5 text-left text-[12px] leading-relaxed text-muted underline decoration-border-strong underline-offset-4 transition-colors hover:text-foreground disabled:cursor-not-allowed disabled:opacity-50 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
                >
                  {t('devices.reach.held.signInClearAction')}
                </button>
              </div>
            )}
          </div>
        );
      })()}
      {damaged && !reach.damagedSignIn && reach.damagedActionReady !== false && (
        <div
          role="alert"
          className="flex flex-col gap-3 border-t border-destructive/25 bg-destructive/[0.07] px-5 py-3.5 md:flex-row md:items-center md:gap-4"
        >
          <div className="flex min-w-0 flex-1 items-start gap-3.5">
            <span className="flex w-9 shrink-0 justify-center pt-0.5 text-destructive-ink [&_svg]:size-4"><TriangleAlert /></span>
            <div className="min-w-0 flex-1">
              <div className="text-[13px] font-medium text-foreground">{t('devices.reach.held.damagedLead')}</div>
              <p className="mt-0.5 max-w-2xl text-pretty text-[12px] leading-relaxed text-muted">
                {t(reach.organization ? 'devices.reach.held.damagedBodyOrganization' : 'devices.reach.held.damagedBody')}
              </p>
              {reach.damagedRefusal && (
                <p role="alert" className="mt-2 text-[12px] leading-relaxed text-destructive-ink">
                  <KeptTail text={rebindRefusalText(t, reach.damagedRefusal)} />
                </p>
              )}
            </div>
          </div>
          <div className="shrink-0 max-md:pl-[50px]">
            <Button type="button" variant="secondary" size="sm" onClick={actions.onOpenRebind ?? actions.onOpenConnection}>
              {t('devices.reach.held.damagedAction')}
            </Button>
          </div>
        </div>
      )}
      {operate && on && !damaged && (
        <div className="border-t border-border"><OptimizeRow optimize={optimize} onOptimize={actions.onOptimizeRoute} /></div>
      )}
      {/* Who gets in is said in one place: remote access above, and under it whether a new device needs his yes. */}
      {guard && !operate && !damaged && <GuardRow guard={guard} desktopFirst={desktopFirst} onChange={actions.onGuardChange} onDismiss={actions.onDismissGuardNote} />}
      {/* The third way belongs to that gate: there while the gate is on. */}
      {/* Without remote access there is no address to make it at: then only one that is there is shown. */}
      {guard?.on && passkey && (reach.state === 'on' || passkey.state === 'counts') && !operate && !damaged && <PasskeyRow passkey={passkey} onMake={actions.onMakePasskey} onRemove={actions.onRemovePasskey} />}
      <button
        type="button"
        onClick={actions.onOpenConnection}
        className="flex items-center justify-between border-t border-border px-5 py-2.5 text-left text-[12px] text-muted transition-colors hover:bg-field/60 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-ring"
      >
        <span>{t('devices.reach.connection')}</span>
        <ChevronRight className="size-4" />
      </button>
    </SettingsPanel>
  );
}

function functionDetail(t: TFunction, language: string, device: Device, fn: DeviceFunction): string {
  switch (fn.kind) {
    case 'notifications':
      return t(device.kind === 'host' ? 'devices.capability.notificationsHost' : 'devices.capability.notificationsPush');
    case 'health': {
      if (!fn.on) return t('devices.capability.healthOff');
      if (fn.awaitingAdoption === true) return t('devices.capability.healthUpdateRequired');
      const data = upperFirst(healthText(t, language, fn.data));
      const synced = fn.syncedAt ? timeParts(fn.syncedAt, language) : null;
      return synced ? t(healthSyncedKeys[synced.day], { data, date: synced.date, time: synced.time }) : data;
    }
    case 'schedule':
      return t('devices.capability.scheduleDetail');
    case 'computerUse':
      return t(device.self ? 'devices.capability.computerUseHere' : 'devices.capability.computerUseThere');
  }
}

const computerUseKeys = {
  ready: 'devices.capability.computerUseReady',
  needs_permission: 'devices.capability.computerUseNeedsPermission',
  off: 'devices.capability.stateOff',
  unavailable: 'devices.capability.computerUseUnavailable',
} as const satisfies Record<Extract<DeviceFunction, { kind: 'computerUse' }>['status'], TranslationKey>;

const functionState = (t: TFunction, fn: DeviceFunction) => (
  fn.kind === 'computerUse' ? t(computerUseKeys[fn.status]) : t(fn.on ? 'devices.capability.stateOn' : 'devices.capability.stateOff')
);
const functionOn = (fn: DeviceFunction) => (fn.kind === 'computerUse' ? fn.status === 'ready' : fn.on);

/** 「健康 · 今天 07:42 同步」: that this person's Health is connected, and when it last came. Never what came. */
function healthLine(t: TFunction, language: string, device: Device): string | null {
  const health = device.functions.find((each): each is Extract<DeviceFunction, { kind: 'health' }> => each.kind === 'health');
  const synced = health?.on && health.awaitingAdoption !== true && health.syncedAt ? timeParts(health.syncedAt, language) : null;
  return synced && t(healthSyncedKeys[synced.day], { data: t(functionKeys.health), date: synced.date, time: synced.time });
}

function DeviceRow({ device, onOpen }: { device: Device; onOpen?: (id: string) => void }) {
  const { t, i18n } = useTranslation();
  const Icon = deviceIcon[device.kind];
  const health = healthLine(t, i18n.language, device);
  const offered = device.functions.filter((each) => functionOn(each) && !(health && each.kind === 'health')).map((each) => t(functionKeys[each.kind]));
  // A device with no name of its own is already named by its kind: the line does not say it twice.
  // An unknown kind ("设备") says nothing a name does not.
  const bare = !device.client.version && !device.client.platform;
  const client = bare && (device.name === null || device.client.kind === 'other') ? null : clientText(t, device.client);
  // Rows with no name are told apart by when they signed in.
  const signedIn = unrecognized(device) && device.signedInAt ? signedInText(t, device.signedInAt, i18n.language) : null;
  const second = joinParts(t, [device.person, client, signedIn, device.pushOnly ? t('devices.list.pushOnly') : offered.join(t('devices.listSeparator'))]);
  // Where it is now: the path of a connection observed right now, or when it was last here. The
  // computer the page is open on says nothing: the page being open is the fact. Nor does an iPhone that
  // syncs Health: it has been heard from, whenever its App was last opened (the detail says that).
  const where = device.self && !device.online?.path ? null : device.online ? (
    <>
      <StatusDot tone="running" />
      <span className="text-foreground">{connectionText(t, device.online, false)}</span>
    </>
  ) : device.lastActiveAt && !health ? <span>{deviceTime(device.lastActiveAt, t, i18n.language, 'ago')}</span> : null;
  // Signed in, not let in. The row says so in the place where others say where they are.
  if (device.waiting) {
    const from = device.record ? recordFrom(t, i18n.language, device.record) : null;
    const asks = <span data-device-waiting="" className="font-medium text-gold-ink">{t('devices.guard.waiting')}</span>;
    return (
      <button
        type="button"
        onClick={() => onOpen?.(device.id)}
        className="flex w-full items-center gap-3.5 border-b border-border bg-gold/[0.06] px-5 py-3 text-left transition-colors last:border-b-0 hover:bg-gold/10 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-ring"
      >
        <span className="flex size-9 shrink-0 items-center justify-center rounded-lg bg-gold/10 text-gold-ink"><Icon size={18} /></span>
        <div className="min-w-0 flex-1">
          <div className="min-w-0 truncate text-[13px] font-medium text-foreground">{deviceName(t, device)}</div>
          <div className="mt-0.5 text-[11px] leading-relaxed text-muted md:truncate">
            {joinParts(t, [device.person, device.record ? deviceTime(device.record.at, t, i18n.language, 'stamp') : null, from])}
          </div>
          <div className="mt-1 text-[11px] md:hidden">{asks}</div>
        </div>
        <div className="hidden shrink-0 text-[12px] md:block">{asks}</div>
        <ChevronRight className="size-4 shrink-0 text-muted" />
      </button>
    );
  }
  return (
    <button
      type="button"
      onClick={() => onOpen?.(device.id)}
      className="flex w-full items-center gap-3.5 border-b border-border px-5 py-3 text-left transition-colors last:border-b-0 hover:bg-field/60 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-ring"
    >
      <IconTile><Icon size={18} /></IconTile>
      <div className="min-w-0 flex-1">
        <div className="flex min-w-0 flex-wrap items-center gap-x-2 gap-y-1">
          <span className="min-w-0 truncate text-[13px] font-medium text-foreground">{deviceName(t, device)}</span>
          {device.self && <Badge variant="info">{t('devices.list.thisDevice')}</Badge>}
          {device.kind === 'host' && <Badge variant="secondary">{t('devices.list.runsAvibe')}</Badge>}
        </div>
        <div className="mt-0.5 text-[11px] leading-relaxed text-muted md:truncate">{second}</div>
        {/* ui/design: settings/devices-health/owner-phone */}
        {health && <div data-device-health="" className="mt-0.5 text-[11px] leading-relaxed text-foreground">{health}</div>}
        {where && <div className="mt-1 flex items-center gap-1.5 text-[11px] text-muted md:hidden">{where}</div>}
      </div>
      {where && <div className="hidden shrink-0 items-center gap-1.5 text-[12px] text-muted md:flex">{where}</div>}
      <ChevronRight className="size-4 shrink-0 text-muted" />
    </button>
  );
}

function ActivityRow({ item, wide }: { item: DeviceActivity; wide?: boolean }) {
  const { t, i18n } = useTranslation();
  return (
    <div className="flex items-baseline gap-3 border-b border-border px-5 py-2.5 last:border-b-0">
      <span className={`shrink-0 text-[11px] tabular-nums text-muted ${wide ? 'w-28' : 'w-24'}`}>{deviceTime(item.at, t, i18n.language, 'stamp')}</span>
      <span className="min-w-0 flex-1 text-[12px] leading-relaxed text-foreground">{activityText(t, i18n.language, item)}</span>
      {/* The device, where the sentence itself does not already name it. */}
      {item.device && (item.event.kind === 'healthRead'
        || ((item.event.kind === 'alarmCreated' || item.event.kind === 'reminderCreated') && !item.event.confirmed)) && (
        <span className="hidden shrink-0 text-[11px] text-muted md:inline">{item.device}</span>
      )}
    </div>
  );
}

/** A device's detail: where it is, what it offers, what it did lately, one way out. */
function DeviceDetail({ device, account, member, healthOffered, healthHistory, proposed, guardOn = false, answer, actions }: {
  answer?: WaitingAnswer['answer'];
  device: Device; account?: string; member: boolean; healthHistory?: boolean | null; proposed?: ReactNode; actions: DevicesPageActions;
  /** Whether this person may connect Health here: everybody who can chat, not a viewer. */
  healthOffered: boolean;
  /** New devices need a yes, so signing in again does not bring this one back by itself. */
  guardOn?: boolean;
}) {
  const { t, i18n } = useTranslation();
  const Icon = deviceIcon[device.kind];
  const facts: Array<[string, string, (string | null)?]> = [];
  if (device.online) {
    facts.push([t('devices.detail.connection'), connectionText(t, device.online, true)]);
  } else if (device.lastActiveAt) {
    facts.push([t('devices.detail.lastActive'), deviceTime(device.lastActiveAt, t, i18n.language, 'ago')]);
  }
  if (device.signedInAt) facts.push([t('devices.detail.signedIn'), deviceTime(device.signedInAt, t, i18n.language, 'date')]);
  // What this Avibe wrote down when the device first came. design: device/new/list-known-detail-phone
  const { record } = device;
  if (record) {
    const when = deviceTime(record.at, t, i18n.language, 'stamp');
    const from = recordFrom(t, i18n.language, record);
    const seen = recordSeen(t, record);
    if (device.waiting) {
      if (device.account) facts.push([t('devices.guard.facts.account'), device.account]);
      facts.push([t('devices.guard.facts.time'), when]);
      if (from || seen) facts.push([t('devices.guard.facts.from'), from ?? seen!, from ? seen : null]);
    } else {
      // One taken over from before has no first coming on record, only how it came to be confirmed.
      if (record.recorded !== false) facts.push([t('devices.guard.facts.firstCame'), joinParts(t, [when, from]), seen]);
      const yes = recordYes(t, record);
      if (yes) facts.push([t('devices.guard.facts.yes'), yes]);
    }
  }
  const wayOut = device.pushOnly
    ? t('devices.detail.pushOnly')
    : guardOn
      ? device.group === 'others'
        ? device.person ? t('devices.guard.detail.signOutPerson', { person: device.person }) : t('devices.guard.detail.signOutPersonPlain')
        : account ? t(member ? 'devices.guard.detail.signOutMember' : 'devices.guard.detail.signOutOwn', { account }) : t('devices.guard.detail.signOutPlain')
    : device.group === 'others'
      ? device.person ? t('devices.detail.signOutPerson', { person: device.person }) : t('devices.detail.signOutPersonPlain')
      : account
        ? t(member ? 'devices.detail.signOutMember' : 'devices.detail.signOutOwn', { account })
        : t('devices.detail.signOutPlain');
  const functions: DeviceFunction[] = (() => {
    if (!healthOffered || device.kind !== 'iphone' || device.group !== 'mine' || device.pushOnly
        || device.functions.some((each) => each.kind === 'health')) {
      return device.functions;
    }
    const offHealth: DeviceFunction = { kind: 'health', on: false, canChange: false, data: [] };
    const notificationsIndex = device.functions.findIndex((each) => each.kind === 'notifications');
    if (notificationsIndex === -1) return [offHealth, ...device.functions];
    return [
      ...device.functions.slice(0, notificationsIndex + 1),
      offHealth,
      ...device.functions.slice(notificationsIndex + 1),
    ];
  })();
  return (
    <Dialog open onOpenChange={(open) => { if (!open) actions.onCloseDevice?.(); }}>
      <DialogContent className="max-w-md gap-0 p-0 max-md:p-0" closeLabel={t('common.close')}>
        <DialogHeader className="px-6 pb-4 pt-6 max-md:px-5 max-md:pt-3">
          <div className="flex items-center gap-3.5">
            <IconTile><Icon size={18} /></IconTile>
            <div className="min-w-0 text-left">
              <DialogTitle className="truncate text-[15px]">{deviceName(t, device)}</DialogTitle>
              <DialogDescription className="mt-0.5 truncate text-[12px]">
                {joinParts(t, [device.person, clientText(t, device.client)])}
              </DialogDescription>
            </div>
          </div>
        </DialogHeader>
        {facts.length > 0 && (
          <dl className="grid grid-cols-[72px_minmax(0,1fr)] gap-x-4 gap-y-1.5 border-t border-border px-6 py-3.5 text-[12px] max-md:px-5">
            {facts.map(([label, value, note]) => (
              <div key={label} className="contents">
                <dt className="text-muted">{label}</dt>
                <dd className="min-w-0 break-words text-foreground">
                  {value}
                  {note && <span className="block text-[11px] leading-relaxed text-muted">{note}</span>}
                </dd>
              </div>
            ))}
          </dl>
        )}
        {(functions.length > 0 || proposed) && (
          <div className="border-t border-border">
            <div className="px-6 pb-1 pt-3.5 text-[11px] font-semibold text-muted max-md:px-5">{t('devices.detail.functions')}</div>
            {functions.map((each) => {
              const FunctionIcon = functionIcon[each.kind];
              const name = t(functionKeys[each.kind]);
              // His own only: the days of somebody else's iPhone are that person's to clear.
              const showClearHealth = each.kind === 'health' && device.group === 'mine' && healthHistory !== undefined && ((each.on && each.canChange) || healthHistory === true);
              return (
                <div key={each.kind} className="px-6 py-2.5 max-md:px-5">
                  <div className="flex items-center gap-3">
                    <FunctionIcon className="size-4 shrink-0 text-muted" />
                    <div className="min-w-0 flex-1">
                      <div className="text-[13px] font-medium text-foreground">{name}</div>
                      <div className="text-[11px] leading-relaxed text-muted"><KeptTail text={functionDetail(t, i18n.language, device, each)} /></div>
                    </div>
                    {functionControl(each) === 'switch' && each.kind !== 'computerUse' ? (
                      <ToggleSwitch enabled={each.on} onClick={() => actions.onFunctionChange?.(device.id, each.kind, !each.on)} label={name} />
                    ) : (
                      <span className="shrink-0 text-right text-[12px] text-muted">{functionState(t, each)}</span>
                    )}
                  </div>
                  {showClearHealth && (
                    <div className="mt-1 pl-7">
                      <Button
                        variant="ghost"
                        size="compact"
                        className="-ml-2 text-destructive-ink"
                        onClick={actions.onClearHealth}
                      >
                        {t('devices.health.clearAction')}
                      </Button>
                    </div>
                  )}
                </div>
              );
            })}
            {proposed}
            {device.group === 'others' && (
              <p className="px-6 pb-1 pt-1 text-[11px] leading-relaxed text-muted max-md:px-5"><KeptTail text={t('devices.detail.othersFunctions')} /></p>
            )}
            <div className="h-2" />
          </div>
        )}
        {device.recent && device.recent.length > 0 && (
          <div className="border-t border-border pb-1">
            <div className="px-6 pb-1 pt-3.5 text-[11px] font-semibold text-muted max-md:px-5">{t('devices.detail.recent')}</div>
            {device.recent.map((item) => (
              <div key={item.id} className="flex items-baseline gap-3 px-6 py-1.5 max-md:px-5">
                <span className="w-24 shrink-0 text-[11px] tabular-nums text-muted">{deviceTime(item.at, t, i18n.language, 'stamp')}</span>
                <span className="min-w-0 flex-1 text-[12px] leading-relaxed text-foreground">{activityText(t, i18n.language, item)}</span>
              </div>
            ))}
          </div>
        )}
        {device.waiting && (
          // The same question as on the card, the same two answers.
          <div className="border-t border-border px-6 py-4 max-md:px-5">
            {answer === 'no'
              ? <div role="status"><AfterNo said={t('devices.guard.card.keptOut')} other={device.group === 'others'} /></div>
              : <KnockAnswers other={device.group === 'others'} busy={answer === 'busy'} onAnswer={(yes) => actions.onAnswerWaiting?.(device.id, yes)} />}
          </div>
        )}
        {device.kind !== 'host' && !device.waiting && (
          <div className="flex flex-col gap-2 border-t border-border px-6 py-4 max-md:px-5 md:flex-row md:items-center md:justify-between">
            <p className="text-[11px] leading-relaxed text-muted md:max-w-[250px]"><KeptTail text={wayOut} /></p>
            <Button variant="destructive-soft" size="sm" className="shrink-0" onClick={() => actions.onSignOutDevice?.(device.id)}>
              <LogOut />{t(device.pushOnly ? 'devices.detail.stopNotifications' : 'devices.detail.signOut')}
            </Button>
          </div>
        )}
      </DialogContent>
    </Dialog>
  );
}

/**
 * 「添加设备」: where each client is really obtained today. The iPhone App is a TestFlight beta,
 * not in the App Store; there is no Android app, so an Android phone uses the web page from its
 * home screen; Avibe Desktop is downloaded from avibe.bot for Mac and Windows. One code at a time.
 */
function AddDevice({ kind, host, account, inline = false, restart = false, owner = false, computerOnly = false, storageWaiting = false, proposed, actions }: {
  kind: AddKind; host: string; account?: string; inline?: boolean; restart?: boolean; owner?: boolean; computerOnly?: boolean; storageWaiting?: boolean;
  proposed?: DevicesProposal['addOption']; actions: DevicesPageActions;
}) {
  const { t } = useTranslation();
  const effectiveKind: AddKind = computerOnly ? 'computer' : kind;
  const signIn = (withAccount: TranslationKey, plain: TranslationKey) => (account ? t(withAccount, { account }) : t(plain));
  const steps: Record<AddKind, string[]> = {
    iphone: [t('devices.add.iphoneScan'), signIn('devices.add.iphoneSignIn', 'devices.add.iphoneSignInPlain'), t('devices.add.appears')],
    android: [t('devices.add.androidScan'), signIn('devices.add.androidSignIn', 'devices.add.androidSignInPlain'), t('devices.add.androidHomeScreen')],
    computer: [t('devices.add.computerInstall'), signIn('devices.add.computerSignIn', 'devices.add.computerSignInPlain'), t('devices.add.computerBrowser', { host })],
  };
  const note: Record<AddKind, string> = {
    iphone: t('devices.add.iphoneNote'),
    android: t('devices.add.androidNote'),
    computer: t('devices.add.computerNote'),
  };
  const code = effectiveKind === 'iphone' ? TESTFLIGHT_INVITE_URL : instanceUrl(host);
  const body = (
    <div className={inline ? 'px-5 pb-5 pt-1' : ''}>
      {!computerOnly && (
        <SegmentedRadio
          ariaLabel={t('devices.add.which')}
          className="h-auto min-h-9 w-fit max-w-full flex-wrap [&>button]:min-h-8"
          value={proposed ? proposed.id : effectiveKind}
          onChange={(next: string) => { if (next !== proposed?.id) (actions.onAddKindChange ?? noop)(next as AddKind); }}
          options={[
            { id: 'iphone', label: t('devices.add.iphone') },
            { id: 'android', label: t('devices.add.android') },
            { id: 'computer', label: t('devices.add.computer') },
            ...(proposed ? [{ id: proposed.id, label: proposed.label }] : []),
          ]}
        />
      )}
      {/* ui/design: settings/devices/empty-restart. A precondition, so first, above the code: only a quiet home left
          unmoved at its start. */}
      {proposed ? <div className="mt-4">{proposed.body}</div> : <>
      {restart && effectiveKind === 'iphone' && (
        <p className="mt-4 text-[13px] font-medium leading-relaxed text-foreground">
          <RestartAvibeSentence fallback={t('errors.restart_to_link_phone')} linkable={owner} />
        </p>
      )}
      <div className={`${computerOnly ? 'mt-2' : 'mt-4'} flex flex-col gap-5 md:flex-row md:items-start`}>
        {effectiveKind === 'computer' ? (
          <div className="flex shrink-0 flex-col gap-2 md:w-[132px]">
            <Button variant="secondary" size="sm" onClick={actions.onOpenDownloads}><Download />{t('devices.add.downloads')}</Button>
            <span className="text-center font-mono text-[10px] text-muted">{t('devices.add.downloadsFrom')}</span>
          </div>
        ) : (
          <div className="flex shrink-0 flex-col gap-1.5 md:w-[134px]">
            {/* The code stays dark on light in both themes, so every camera reads it. */}
            <div className="self-start rounded-lg border border-edge bg-white p-2.5" data-testid="add-device-code" data-code={code}>
              <QRCodeSVG value={code} size={112} />
            </div>
            {/* A phone cannot scan its own screen: the same address, to copy. */}
            <div className="flex min-w-0 items-center gap-1">
              <span className="min-w-0 truncate font-mono text-[10px] text-muted" title={code}>{code}</span>
              <Button variant="ghost" size="2xs" aria-label={t('devices.add.copyLink')} onClick={() => actions.onCopyLink?.(code)}><Copy /></Button>
            </div>
          </div>
        )}
        <div className="min-w-0 flex-1">
          <ol className="flex list-decimal flex-col gap-1.5 pl-4 text-[13px] leading-relaxed text-foreground [overflow-wrap:anywhere]">
            {steps[effectiveKind].map((step) => <li key={step}>{step}</li>)}
          </ol>
          <p className="mt-2.5 text-[11px] leading-relaxed text-muted"><KeptTail text={note[effectiveKind]} /></p>
        </div>
      </div>
      {storageWaiting && effectiveKind !== 'computer' && (
        <p className="mt-3.5 text-[12px] leading-relaxed text-muted">
          <KeptTail text={t('devices.add.storageWaiting')} />
        </p>
      )}
      </>}
    </div>
  );
  if (inline) return body;
  return (
    <Dialog open onOpenChange={(open) => { if (!open) actions.onCloseAdd?.(); }}>
      <DialogContent className="max-w-lg" closeLabel={t('common.close')}>
        <DialogHeader>
          <DialogTitle>{t('devices.add.title')}</DialogTitle>
        </DialogHeader>
        {body}
      </DialogContent>
    </Dialog>
  );
}

/** Health connections no listed device can be proven to own: one row each, disconnected on its own. */
function UnlinkedHealthPanel({ items, canClear = false, onDisconnect, onClearHealth }: {
  items: UnlinkedHealth[]; canClear?: boolean; onDisconnect?: (id: string) => void; onClearHealth?: () => void;
}) {
  const { t, i18n } = useTranslation();
  return (
    <SettingsPanel title={t('devices.unlinkedHealth.title')} description={<KeptTail text={t('devices.unlinkedHealth.description')} />}>
      {items.map((item) => (
        <div key={item.id} className="flex items-center gap-3.5 border-b border-border px-5 py-3 last:border-b-0">
          <IconTile><HeartPulse size={18} /></IconTile>
          <div className="min-w-0 flex-1">
            <div className="truncate text-[13px] font-medium text-foreground">{item.device || t('devices.kindName.app')}</div>
            <div className="text-[11px] leading-relaxed text-muted">
              {joinParts(t, [
                item.data.length > 0 ? upperFirst(healthText(t, i18n.language, item.data)) : null,
                item.lastSeenAt ? t('devices.unlinkedHealth.lastSeen', { when: deviceTime(item.lastSeenAt, t, i18n.language, 'date') }) : null,
              ])}
            </div>
          </div>
          <Button variant="destructive-soft" size="sm" className="shrink-0" onClick={() => onDisconnect?.(item.id)}>{t('devices.unlinkedHealth.disconnect')}</Button>
        </div>
      ))}
      {canClear && (
        <div className="flex justify-end border-t border-border px-5 py-2.5">
          <Button variant="ghost" size="compact" className="text-destructive-ink" onClick={onClearHealth}>
            {t('devices.health.clearAction')}
          </Button>
        </div>
      )}
    </SettingsPanel>
  );
}

function liveConnectionFromRoute(route: ThisDeviceRoute, measured?: DirectMeasurement): DeviceConnection {
  const { using } = route;
  if (using.kind === 'tunnel') {
    const tunnelMs = measured?.tunnel && measured.tunnel.ok > 0 && measured.tunnel.medianMs !== null
      ? Math.round(measured.tunnel.medianMs)
      : undefined;
    return { path: 'tunnel', ms: tunnelMs };
  }
  const routeLeg = measured?.current && measureLegMatchesUsing(measured.current, using) ? measured.current : null;
  const routeMs = routeLeg && routeLeg.ok > 0 && routeLeg.medianMs !== null
    ? Math.round(routeLeg.medianMs)
    : using.rttMs ?? undefined;
  if (using.kind === 'relay') return { path: 'relay', ms: routeMs };
  return { path: using.kind, family: using.family, ms: routeMs };
}

export function DevicesPageView({
  reach, thisDeviceRoute, thisDeviceRoutePending = false, thisDeviceMeasure, devices, list, activity = [], activityRead, moreActivity, viewer = 'owner', operate = false, optimize, viewerAccount, bulk = null, unlinkedHealth = [], now,
  healthHistory, unrecognizedChange, tunnelRenewedElsewhere = false, remote: remoteSession = false, organization = false, unbind, rebindOffered = true, problem, proxyAccess, deviceChannelWait, deviceChannelRestart = false, deviceStorage, deviceClearAction, ownAvibes, guard, guardOn, passkey, answering, detail, confirm, busy, damagedResetDialog, damagedResetBusy, healthReconnectNotice, claimDone, view = 'page', add, proposal, ...actions
}: DevicesPageViewProps) {
  const { t, i18n } = useTranslation();
  const [mountNow] = useState(() => Date.now());
  const clockMs = now ?? mountNow;
  // The notice about an address changed elsewhere sends the owner to binding again (and then
  // 「更改域名」) only where this instance has binding again.
  const outsideWayOut = rebindOffered;
  const liveSelfConnection = thisDeviceRoute ? liveConnectionFromRoute(thisDeviceRoute, thisDeviceMeasure?.result) : undefined;
  const effectiveDevices = liveSelfConnection
    ? devices.map((each) => (each.self && each.kind !== 'host' ? { ...each, online: liveSelfConnection } : each))
    : devices;
  // Each device says which list it belongs to; nothing is inferred from an absent account.
  const mine = effectiveDevices.filter((each) => each.group === 'mine');
  const others = effectiveDevices.filter((each) => each.group === 'others');
  const unattributed = effectiveDevices.filter((each) => each.group === 'unattributed');
  // Refused, it has left the list and is still read.
  const answered = answering?.device.id === detail ? answering : undefined;
  const opened = effectiveDevices.find((each) => each.id === detail) ?? answered?.device;
  const owner = viewer === 'owner';
  const account = viewerAccount;
  const on = reach.state === 'on';
  const reachDamaged = (reach.state === 'on' || reach.state === 'paused') && reach.damaged === true;
  const signedIn = othersSignedIn(devices);
  const remote = remoteDevices(devices);
  const latest = newestFirst(activity);

  if (view === 'activity') {
    return (
      <SettingsPageShell title={t('devices.activity.title')} subtitle={t('devices.activity.subtitle')} activeTab="remote-access">
        <BackToDevices onBack={actions.onBack} />
        <SettingsPanel>
          {latest.length > 0 ? (
            latest.map((item) => <ActivityRow key={item.id} item={item} wide />)
          ) : activityRead === 'loading' ? (
            <p className="px-5 py-3 text-[12px] text-muted">{t('common.loading')}</p>
          ) : activityRead === 'unknown' ? (
            <div role="alert" className="flex flex-col items-center gap-2.5 px-5 py-6 text-center">
              <p className="text-[12px] text-muted">{t('waits.loadErrorInitial')}</p>
              {actions.onRetry && (
                <Button type="button" variant="outline" size="xs" onClick={actions.onRetry}>
                  {t('common.retry')}
                </Button>
              )}
            </div>
          ) : (
            <p className="px-5 py-3 text-[12px] text-muted">{t('devices.activity.empty')}</p>
          )}
          {moreActivity && (
            <div className="flex justify-center border-t border-border px-5 py-2.5">
              <Button variant="ghost" size="compact" disabled={moreActivity === 'loading'} onClick={actions.onMoreActivity}>
                {moreActivity === 'loading' && <LoaderCircle className="motion-safe:animate-spin" />}
                {t('devices.activity.earlier')}
              </Button>
            </div>
          )}
        </SettingsPanel>
      </SettingsPageShell>
    );
  }

  if (reach.state === 'moved') {
    return (
      <SettingsPageShell title={t('devices.title')} subtitle={t('devices.subtitle')} activeTab="remote-access">
        <ReachCard reach={reach} actions={actions} />
      </SettingsPageShell>
    );
  }

  const self = effectiveDevices.find((each) => each.self);
  const selfKind: 'desktop' | 'phone' = self?.kind === 'iphone' ? 'phone' : 'desktop';
  const ownerReachShown = owner && unbind?.state !== 'unbinding' && problem !== 'restrictedFromAfar' && !((problem === 'offFromAfar' || problem === 'closedFromAfar') && reach.state === 'unknown');
  const healthOffered = owner || operate;
  const operateReachShown = !owner && operate && (reach.state === 'on' || reach.state === 'paused');
  const hasReachBand = (ownerReachShown || operateReachShown) && on;
  const showStandaloneBand = !hasReachBand && Boolean(thisDeviceRoute) && unbind?.state !== 'unbinding'
    && problem !== 'restrictedFromAfar' && problem !== 'offFromAfar' && problem !== 'closedFromAfar';
  const host = devices.find((each) => each.kind === 'host');
  const selfName = self && self.kind !== 'host' ? deviceName(t, self) : null;
  // Until a device besides the computer that runs Avibe is listed, the way to add one is in the list.
  const onlyHost = mine.every((each) => each.kind === 'host');
  const locked = lockedOutCount(devices);
  // A member sees only their own devices, so how many others are locked out is not theirs to count.
  const lockedText = !owner ? t('devices.confirm.turnOffLockedAll') : locked > 0
    ? host?.name
      ? t('devices.confirm.turnOffLocked', { count: locked, host: host.name })
      : t('devices.confirm.turnOffLockedHost', { count: locked })
    : host?.name
      ? t('devices.confirm.turnOffLockedAlone', { host: host.name })
      : t('devices.confirm.turnOffLockedAloneHost');
  // The domain is the owner's: only they are told it is kept for them.
  const kept = t(owner ? 'devices.confirm.turnOffKept' : 'devices.confirm.turnOffKeptMember');
  const ownStay = ownAvibesStay(t, ownAvibes, owner);
  // Who is turning it off is said only when this device is known, and by its name.
  const turnOffBody = selfName
    ? t('devices.confirm.turnOffBodyFrom', { from: t('devices.confirm.turnOffFrom', { device: selfName }), locked: lockedText, kept })
    : t('devices.confirm.turnOffBodyPlain', { locked: lockedText, kept });
  const unlinkedOpen = typeof confirm === 'object' ? unlinkedHealth.find((each) => each.id === confirm.unlinkedHealth) : undefined;
  // Choose the Clear control ONLY from `device_clear_action` (absent/null = no Clear control of either kind).
  const allowHealthClear = deviceClearAction === 'health';
  const allowStorageClear = deviceClearAction === 'storage';
  const visibleHealthHistory = allowHealthClear ? healthHistory : undefined;
  // While device storage is `unusable` (broken storage needing Clear, or `reset_pending`), Add a
  // device offers only Another computer. While `waiting`, opening Avibe and chatting on a phone
  // already work without the device link, so both phone tabs stay visible with one waiting line.
  const computerOnlyAdd = deviceStorage?.state === 'unusable';
  const storageWaiting = deviceStorage?.state === 'waiting';
  // A confirmation never outlives the action the instance currently offers.
  const activeConfirm = (confirm === 'storage-clear' && !allowStorageClear)
    || (confirm === 'health-clear' && !allowHealthClear)
    ? undefined
    : confirm;
  const confirmProps = { busy, onConfirm: actions.onConfirm, onCancel: actions.onCancelConfirm };
  let bulkRow: ReactNode = null;
  if (bulk === 'other_sessions' && signedIn.length > 1) {
    bulkRow = <Button variant="ghost" size="compact" className="text-destructive-ink" onClick={actions.onSignOutOthers}>{t('devices.list.signOutOthers')}</Button>;
  } else if (bulk === 'all_remote' && remote.length > 1) {
    bulkRow = <Button variant="ghost" size="compact" className="text-destructive-ink" onClick={actions.onSignOutOthers}>{t('devices.list.signOutAllRemote')}</Button>;
  }

  return (
    <SettingsPageShell
      title={t('devices.title')}
      subtitle={owner ? t('devices.subtitle') : t('devices.subtitleMemberPlain')}
      activeTab="remote-access"
    >
      {owner && unbind?.state === 'unbinding' && (
        <Notice tone="plain">
          <div className="flex items-center gap-2 text-[13px] text-foreground">
            <LoaderCircle className="size-4 shrink-0 text-muted motion-safe:animate-spin" />
            {t('devices.unbind.unbinding')}
          </div>
        </Notice>
      )}
      {owner && unbind?.state === 'done' && (() => {
        const releaseMs = unbind.releaseAt ? Date.parse(unbind.releaseAt) : NaN;
        const past = Number.isFinite(releaseMs) && releaseMs <= clockMs;
        const nameLine = !unbind.host || past
          ? null
          : unbind.originalAccount
            ? (unbind.releaseAt
              ? t('devices.rebind.asNewCloud.loseName', { host: unbind.host, date: longDay(unbind.releaseAt, i18n.language) })
              : t('devices.rebind.asNewCloud.loseNameDays', { host: unbind.host, count: unbind.holdDays ?? 30 }))
            : unbindNameKeptText(t, unbind.host, unbind.releaseAt ? longDay(unbind.releaseAt, i18n.language) : undefined);
        return (
          <Notice tone="plain">
            <div className="text-balance text-[14px] font-semibold">{t('devices.unbind.done')}</div>
            {nameLine && (
              <p className="mt-1">
                <KeptTail text={nameLine} />
              </p>
            )}
          </Notice>
        );
      })()}
      {owner && unrecognizedChange && (outsideWayOut ? (
        <Notice tone="danger" action={<Button variant="destructive" size="sm" onClick={actions.onOpenRebind}>{t('devices.outsideChange.action')}</Button>}>
          <div className="text-balance text-[14px] font-semibold">{t('devices.outsideChange.title')}</div>
          <p className="mt-1"><KeptTail text={t('devices.outsideChange.body', { host: unrecognizedChange.hostname })} /></p>
          <p className="mt-1"><KeptTail text={t('devices.rebind.copiedData')} /></p>
        </Notice>
      ) : (
        // Neither 「更改域名」 nor binding again is in this release: the fact, and a way out that exists.
        <Notice tone="danger">
          <div className="text-balance text-[14px] font-semibold">{t('devices.outsideChange.title')}</div>
          <p className="mt-1">
            <Trans
              i18nKey="devices.outsideChange.bodySupport"
              values={{ host: unrecognizedChange.hostname, email: SUPPORT_EMAIL }}
              components={{ mail: <a href={`mailto:${SUPPORT_EMAIL}`} className="font-medium underline underline-offset-2" /> }}
            />
          </p>
        </Notice>
      ))}
      {owner && tunnelRenewedElsewhere && unbind?.state !== 'unbinding' && (
        /* ui/design: settings/devices/renewed-elsewhere */
        <Notice
          tone="danger"
          action={!organization && rebindOffered ? (
            <Button variant="destructive" size="sm" onClick={actions.onOpenRebind}>
              {t('devices.rebind.action')}
            </Button>
          ) : undefined}
        >
          <div className="text-balance text-[14px] font-semibold">{t('devices.renewedElsewhere.title')}</div>
          <p className="mt-1"><KeptTail text={t('devices.renewedElsewhere.body')} /></p>
          <p className="mt-1">
            <KeptTail
              text={t(
                organization
                  ? 'devices.renewedElsewhere.organization'
                  : remoteSession
                    ? 'devices.renewedElsewhere.fromElsewhere'
                    : 'devices.renewedElsewhere.atComputer',
              )}
            />
          </p>
        </Notice>
      )}
      {/* After turning remote access off from afar, not reading its state is the expected result:
          the notice below says so, and the card does not add "cannot be read" to it. After this
          device shut itself out with 「只允许这台电脑」 nothing here can be asked of the instance any
          more, whatever was last read: the card and its 「开启远程访问」 are not offered. */}
      {/* While an unbinding runs, the notice above is all there is to say about remote access. */}
      {ownerReachShown && <ReachCard reach={reach} thisDeviceRoute={thisDeviceRoute} thisDeviceRoutePending={thisDeviceRoutePending} thisDeviceMeasure={thisDeviceMeasure} selfKind={selfKind} terminal={rebindOffered} ownStay={ownStay} guard={guard} passkey={passkey} desktopFirst={devices.some(desktopTooOld)} actions={actions} />}
      {operateReachShown && <ReachCard reach={reach} thisDeviceRoute={thisDeviceRoute} thisDeviceRoutePending={thisDeviceRoutePending} thisDeviceMeasure={thisDeviceMeasure} selfKind={selfKind} operate optimize={optimize} actions={actions} />}
      {showStandaloneBand && thisDeviceRoute && (
        <SettingsPanel>
          <ThisDeviceRouteBand standalone route={thisDeviceRoute} measure={thisDeviceMeasure} selfKind={selfKind} onMeasure={actions.onMeasureRoute} />
        </SettingsPanel>
      )}
      {healthReconnectNotice && (
        <Notice
          tone="plain"
          action={actions.onDismissHealthReconnect ? (
            <Button variant="ghost" size="xs" onClick={actions.onDismissHealthReconnect}>{t('devices.notice.dismiss')}</Button>
          ) : undefined}
        >
          <KeptTail text={t('devices.reach.held.healthReconnect')} />
        </Notice>
      )}
      {problem && (
        <Notice action={<Button variant="ghost" size="xs" onClick={actions.onDismissNotice}>{t('devices.notice.dismiss')}</Button>}>
          <KeptTail text={t(problemKeys[problem])} />
        </Notice>
      )}
      {deviceStorage?.state === 'waiting' && deviceStorage.next && (
        /* ui/design: settings/devices/storage-waiting-phone */
        <Notice tone="plain">
          <RestartAvibeSentence
            fallback={deviceStorage.next}
            linkable={owner && deviceStorage.key === DEVICE_STORAGE_WAITING_KEY}
            keepTail
          />
        </Notice>
      )}
      {deviceStorage?.state === 'unusable' && deviceStorage.next && (
        /* ui/design: settings/devices/storage-unusable-phone */
        <Notice
          tone="warning"
          action={allowStorageClear ? (
            <Button variant="destructive-soft" size="sm" disabled={busy} onClick={actions.onClearStorage}>
              {t('devices.storage.clearAction')}
            </Button>
          ) : undefined}
        >
          <KeptTail text={deviceStorage.next} />
        </Notice>
      )}

      {/* While the binding is damaged, the device list cannot be read until sign-in finishes;
          hide the card rather than showing a dead-end "cannot be read / Retry" error. */}
      {/* ui/design: settings/devices/device-channel-wait-zh */}
      {!reachDamaged && (
        <SettingsPanel
          title={t('devices.list.mine')}
          descriptionFullWidth={Boolean(deviceChannelWait)}
          description={deviceChannelWait
            ? (
              <span className="[overflow-wrap:anywhere]">
                {t('devices.deviceChannelWait', {
                  label: sanitizeDeviceChannelWaitLabel(deviceChannelWait.label),
                  pid: deviceChannelWait.pid,
                })}
              </span>
            )
            : undefined}
          actions={on && !onlyHost
            ? <Button variant="text" size="compact" onClick={actions.onAddDevice}><Plus />{t('devices.list.add')}</Button>
            : undefined}
        >
          {mine.map((each) => (
            <Fragment key={each.id}>
              <DeviceRow device={each} onOpen={actions.onOpenDevice} />
              {/* Not bound, and the instance says other devices on its network get in without signing
                  in: one line under the computer's own row, with the way back to this computer only. */}
              {owner && each.kind === 'host' && each.networkOpen === true && problem !== 'restrictedFromAfar' && (
                <div className="flex flex-col gap-2.5 border-b border-border px-5 py-3 last:border-b-0 md:flex-row md:items-center md:justify-between md:gap-4">
                  <p className="text-[12px] leading-relaxed text-foreground"><KeptTail text={t('devices.networkOpen.body')} /></p>
                  <Button variant="secondary" size="xs" className="shrink-0 self-start md:self-auto" disabled={busy} onClick={actions.onThisComputerOnly}>
                    {t('devices.networkOpen.action')}
                  </Button>
                </div>
              )}
              {/* The other position, said on the computer itself: the fact, and nothing to press. The
                  one way to let other devices in that this page offers is remote access; whoever
                  opened the Avibe to its network changes that where they did, in Settings · Service. */}
              {owner && each.kind === 'host' && each.self && each.networkOpen === false && (
                <p className="border-b border-border px-5 py-3 text-[12px] leading-relaxed text-muted last:border-b-0">
                  <KeptTail text={t('devices.networkOpen.closedBody')} />
                </p>
              )}
            </Fragment>
          ))}
          {mine.length === 0 && (list === 'unknown' ? (
            <div role="alert" className="flex flex-col gap-3 px-5 py-3 md:flex-row md:items-center md:justify-between">
              <p className="text-[12px] leading-relaxed text-foreground">{t('devices.list.unknown')}</p>
              <Button variant="secondary" size="xs" onClick={actions.onRetry}><RefreshCw />{t('common.retry')}</Button>
            </div>
          ) : (
            <p className="px-5 py-3 text-[12px] text-muted">{t(list === 'loading' ? 'common.loading' : 'devices.list.empty')}</p>
          ))}
          {owner && (reach.state === 'off' || (reach.state === 'paused' && !reach.stuck)) && mine.length === 1 && onlyHost && (
            <p className="px-5 py-3 text-[12px] text-muted">{t('devices.list.emptyOff')}</p>
          )}
          {on && onlyHost && (
            <div className={mine.length > 0 ? 'border-t border-border' : undefined}>
              <div className="px-5 pb-2 pt-4 text-[13px] font-semibold text-foreground">{t('devices.list.add')}</div>
              <AddDevice inline kind={computerOnlyAdd ? 'computer' : (add ?? 'iphone')} computerOnly={computerOnlyAdd} storageWaiting={storageWaiting} host={reach.host} account={account} restart={deviceChannelRestart} owner={owner} proposed={proposal?.addOption} actions={actions} />
            </div>
          )}
          {/* Who else can get in, where the card asks about devices nobody recognises. Plain: the
              operator set this up on purpose. Only the range sentence is a warning. */}
          {owner && proxyAccess && (
            <div className="border-b border-border px-5 py-3 text-[12px] leading-relaxed text-foreground last:border-b-0">
              <p><KeptTail text={t('devices.proxyAccess.body', { hosts: proxyAccess.origins.join(t('devices.listSeparator')) })} /></p>
              {proxyAccess.peerScope === 'range' && <p className="mt-1 text-gold-ink"><KeptTail text={t('devices.proxyAccess.range')} /></p>}
              <p className="mt-1 text-[11px] text-muted"><KeptTail text={t('devices.proxyAccess.where')} /></p>
            </div>
          )}
          {bulkRow && (
            <div className="flex items-center justify-between gap-3 px-5 py-2.5">
              <span className="text-[11px] text-muted">{t('devices.list.unrecognised')}</span>
              {bulkRow}
            </div>
          )}
        </SettingsPanel>
      )}

      {owner && others.length > 0 && (
        <SettingsPanel title={t('devices.list.others')} description={t('devices.list.othersHint')}>
          {others.map((each) => <DeviceRow key={each.id} device={each} onOpen={actions.onOpenDevice} />)}
        </SettingsPanel>
      )}

      {owner && unattributed.length > 0 && (
        <SettingsPanel title={t('devices.list.unattributed')} description={<KeptTail text={t('devices.list.unattributedHint')} />}>
          {unattributed.map((each) => <DeviceRow key={each.id} device={each} onOpen={actions.onOpenDevice} />)}
        </SettingsPanel>
      )}

      {unlinkedHealth.length > 0 && (
        <UnlinkedHealthPanel
          items={unlinkedHealth}
          canClear={visibleHealthHistory !== undefined}
          onDisconnect={actions.onDisconnectHealth}
          onClearHealth={visibleHealthHistory !== undefined ? actions.onClearHealth : undefined}
        />
      )}

      {visibleHealthHistory === true && unlinkedHealth.length === 0 && !mine.some((each) => each.functions.some((fn) => fn.kind === 'health' && fn.on)) && (
        <SettingsPanel>
          <div className="flex flex-col gap-2 px-5 py-3 md:flex-row md:items-center md:gap-3.5">
            <div className="flex min-w-0 flex-1 items-center gap-3.5">
              <IconTile><HeartPulse size={18} /></IconTile>
              <div className="min-w-0 flex-1">
                <div className="text-[13px] font-medium text-foreground">{t('devices.capability.health')}</div>
                {healthOffered && <div className="text-[11px] leading-relaxed text-muted"><KeptTail text={t('devices.capability.healthOff')} /></div>}
              </div>
            </div>
            <Button
              variant="ghost"
              size="compact"
              className="shrink-0 self-start text-destructive-ink max-md:ml-[42px] md:self-auto"
              onClick={actions.onClearHealth}
            >
              {t('devices.health.clearAction')}
            </Button>
          </div>
        </SettingsPanel>
      )}

      {latest.length > 0 && (
        <SettingsPanel
          title={t('devices.list.recentActivity')}
          actions={<Button variant="text" size="compact" onClick={actions.onShowActivity}>{t('devices.list.all')}<ChevronRight /></Button>}
        >
          {latest.slice(0, RECENT_ACTIVITY_LIMIT).map((item) => <ActivityRow key={item.id} item={item} />)}
        </SettingsPanel>
      )}

      {add && on && !onlyHost && <AddDevice kind={computerOnlyAdd ? 'computer' : add} computerOnly={computerOnlyAdd} storageWaiting={storageWaiting} host={reach.host} account={account} restart={deviceChannelRestart} owner={owner} proposed={proposal?.addOption} actions={actions} />}
      {opened && !activeConfirm && <DeviceDetail device={opened} account={account} member={!owner} healthOffered={healthOffered} healthHistory={visibleHealthHistory} proposed={proposal?.detailFunctions} guardOn={guardOn} answer={answered?.answer} actions={actions} />}
      {(opened && activeConfirm === 'health-off' || unlinkedOpen) && (
        <Confirm title={t('devices.confirm.healthOffTitle')} body={t('devices.confirm.healthOffBody')} action={t('devices.confirm.healthOffAction')} {...confirmProps} />
      )}
      {activeConfirm === 'health-clear' && allowHealthClear && (
        <Confirm title={t('devices.confirm.healthClearTitle')} body={t('devices.confirm.healthClearBody')} action={t('devices.confirm.healthClearAction')} {...confirmProps} />
      )}
      {activeConfirm === 'storage-clear' && allowStorageClear && (
        <Confirm title={t('devices.confirm.storageClearTitle')} body={t('devices.confirm.storageClearBody')} action={t('devices.confirm.storageClearAction')} {...confirmProps} />
      )}
      {activeConfirm === 'turn-off' && (
        <Confirm title={t('devices.confirm.turnOffTitle')} body={turnOffBody} action={t('devices.confirm.turnOffAction')} {...confirmProps}>
          {ownStay ? <p className="text-sm leading-relaxed text-muted">{ownStay}</p> : null}
        </Confirm>
      )}
      {activeConfirm === 'this-computer-only' && (
        <Confirm title={t('devices.networkOpen.confirmTitle')} body={t('devices.networkOpen.confirmBody')} action={t('devices.networkOpen.action')} {...confirmProps} />
      )}
      {activeConfirm === 'remove-others' && (
        <Confirm
          title={t('devices.confirm.removeOthersTitle')}
          body={account
            ? t('devices.confirm.removeOthersBody', { count: signedIn.length, account })
            : t('devices.confirm.removeOthersBodyPlain', { count: signedIn.length })}
          action={t('devices.confirm.removeOthersAction')}
          {...confirmProps}
        />
      )}
      {activeConfirm === 'remove-all-remote' && (
        <Confirm
          title={t('devices.confirm.removeAllRemoteTitle')}
          body={t('devices.confirm.removeAllRemoteBody')}
          action={t('devices.confirm.removeOthersAction')}
          {...confirmProps}
        />
      )}
      {claimDone && <ClaimDoneDialog done={claimDone} onClose={actions.onCloseClaimDone} />}
      {damagedResetDialog && (
        <RebindDialogs
          dialog={damagedResetDialog}
          state={{ state: 'damaged' }}
          host={reach.state === 'on' || reach.state === 'paused' ? reach.host : undefined}
          busy={damagedResetBusy}
          actions={{
            onRebindAsNewConfirm: actions.onConfirmClearDamagedBinding,
            onRebindClose: actions.onCloseClearDamagedBinding,
            onRebindTurnOn: actions.onCloseClearDamagedBinding,
          }}
        />
      )}
    </SettingsPageShell>
  );
}
