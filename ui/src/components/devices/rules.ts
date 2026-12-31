// What the Devices views decide from their data, kept apart from the markup so the containers can
// ask the same questions (does this need a confirmation?) before they open one.
import type { TFunction } from 'i18next';

import type { TranslationKey } from '@/i18n/types';
import { dayText, healthText, recordFrom, timeParts } from './format';
import { passkeyName } from './passkeyWay';
import { instanceUrl } from './paths';
import type { Device, DeviceActivity, DeviceFunction, DeviceRecord, RenameDevice, TunnelSetting } from './types';

/** The Avibe App's TestFlight invitation; TestFlight lists the App as 「Avibe OS」. */
export const TESTFLIGHT_INVITE_URL = 'https://testflight.apple.com/join/HXqwMqeX';
import { DOMAIN_SUFFIX } from '../DomainField';
import { compareVersions } from '../update/versions';

/** Every domain this Avibe can claim ends so (one source: DomainField). */
export { DOMAIN_SUFFIX };
/** The name part of a domain this Avibe can claim, or the host as it is. */
export const prefixOf = (host: string) => (host.endsWith(DOMAIN_SUFFIX) ? host.slice(0, -DOMAIN_SUFFIX.length) : host);

/** Turning a device's Health off ends its sync (what it synced stays), and only the iPhone can
 *  connect it again: it always asks first. Signing a device out loses nothing and never asks. */
export const functionOffNeedsConfirm = (fn: DeviceFunction) => fn.kind === 'health';

/** Signing out every other device always asks first. */
export const signOutOthersNeedsConfirm = () => true;

/** Turning remote access off from anywhere but the computer that runs Avibe locks this device out:
 *  it asks first unless this device is known to be that computer. */
export const turnOffNeedsConfirm = (devices: Device[]) => devices.find((each) => each.self)?.kind !== 'host';

/**
 * How a function shows in a device's detail: a switch, or its state only. The instance says whether
 * this viewer may change it; Computer Use is never changed here; Health, once off, connects again
 * only on the iPhone. A switch that would be refused when pressed is never drawn.
 */
export const functionControl = (fn: DeviceFunction): 'switch' | 'state' => {
  if (fn.kind === 'computerUse' || !fn.canChange) return 'state';
  if (fn.kind === 'health' && !fn.on) return 'state';
  return 'switch';
};

/** My own signed-in devices other than this one and the computer that runs Avibe. */
export const othersSignedIn = (devices: Device[]) =>
  devices.filter((each) => each.group === 'mine' && each.kind !== 'host' && !each.self && !each.waiting);

/** Every remote device, mine or not (what the computer itself can sign out at once). */
/** A Desktop app of another computer that keeps nothing this Avibe could know it by at its next start: it did not up to 3.3.0. */
export const desktopTooOld = (device: Device) =>
  device.kind === 'desktop' && !device.waiting && !((compareVersions(device.client.version ?? '', '3.3.0') ?? 0) > 0);

export const remoteDevices = (devices: Device[]) => devices.filter((each) => each.kind !== 'host' && !each.waiting);

/** How many of everyone's devices besides this one turning remote access off locks out: all but
 *  the host. While this device is not known it is one of them, so it is not counted twice. */
export const lockedOutCount = (devices: Device[]) => {
  const remote = devices.filter((each) => each.group !== 'unattributed' && each.kind !== 'host' && !each.self && !each.pushOnly && !each.waiting);
  return devices.some((each) => each.self) ? remote.length : Math.max(0, remote.length - 1);
};

/** The latest entries first, whatever order they came in. */
export const newestFirst = (items: DeviceActivity[]) =>
  [...items].sort((a, b) => Date.parse(b.at) - Date.parse(a.at));

/** How many entries the Devices page itself shows; the rest are in the activity list. */
export const RECENT_ACTIVITY_LIMIT = 5;

/** One activity entry, in the page's own words. A device no longer listed is said as such. */
export function activityText(t: TFunction, language: string, item: DeviceActivity): string {
  const { event } = item;
  // A device no longer listed has its own sentences: in Chinese a name is set off by a space, a phrase is not.
  const device = item.device;
  switch (event.kind) {
    case 'signedIn':
      return device ? t('devices.activity.signedIn', { device }) : t('devices.activity.formerSignedIn');
    case 'firstSignedIn':
    case 'asked': {
      const said = event.kind === 'asked'
        ? t('devices.guard.activity.asked', { device: device ?? t('devices.kindName.other') })
        : device ? t('devices.guard.activity.firstSignedIn', { device }) : t('devices.guard.activity.formerFirstSignedIn');
      const from = recordFrom(t, language, event);
      return from ? t('devices.guard.activity.from', { said, from }) : said;
    }
    case 'passkeyMade':
      return t('devices.guard.activity.passkeyMade', { name: passkeyName(t, event.key, event.key) });
    case 'passkeyRemoved': {
      const said = t('devices.guard.activity.passkeyRemoved', { name: passkeyName(t, event.key, event.key) });
      return event.actor ? t('devices.guard.activity.by', { said, actor: event.actor }) : said;
    }
    case 'letIn':
      if (event.passkey) return t('devices.guard.activity.letInPasskey', { device: device ?? t('devices.kindName.other') });
      return event.actor
        ? t('devices.guard.activity.letInBy', { device: device ?? t('devices.kindName.other'), actor: event.actor })
        : t('devices.guard.activity.letIn', { device: device ?? t('devices.kindName.other') });
    case 'keptOut': {
      const name = device ?? t('devices.kindName.other');
      if (event.link) return t('devices.guard.activity.keptOutLink', { device: name });
      return event.actor ? t('devices.guard.activity.keptOutBy', { device: name, actor: event.actor }) : t('devices.guard.activity.keptOut', { device: name });
    }
    case 'guardOn':
    case 'guardOff': {
      const said = t(event.kind === 'guardOn' ? 'devices.guard.activity.on' : 'devices.guard.activity.off');
      return event.actor ? t('devices.guard.activity.by', { said, actor: event.actor }) : said;
    }
    case 'signedOut':
      if (event.link) return device ? t('devices.guard.activity.signedOutLink', { device }) : t('devices.guard.activity.formerSignedOutLink');
      if (event.actor) {
        return device
          ? t('devices.activity.signedOutBy', { device, actor: event.actor })
          : t('devices.activity.formerSignedOutBy', { actor: event.actor });
      }
      return device ? t('devices.activity.signedOut', { device }) : t('devices.activity.formerSignedOut');
    case 'healthRead': {
      const data = healthText(t, language, event.data);
      const days = event.fromDay === event.toDay
        ? t('devices.activity.day', { day: dayText(event.fromDay, language) })
        : t('devices.activity.days', { from: dayText(event.fromDay, language), to: dayText(event.toDay, language) });
      return event.task
        ? t('devices.activity.healthReadFor', { days, data, task: event.task })
        : t('devices.activity.healthRead', { days, data });
    }
    case 'alarmCreated':
    case 'reminderCreated': {
      const alarm = event.kind === 'alarmCreated';
      const what = event.label
        ? t(alarm ? 'devices.activity.alarmLabelled' : 'devices.activity.reminderLabelled', { label: event.label })
        : t(alarm ? 'devices.activity.alarm' : 'devices.activity.reminder');
      if (!event.confirmed) return what;
      return device ? t('devices.activity.confirmedOn', { what, device }) : t('devices.activity.formerConfirmedOn', { what });
    }
    case 'remoteAccessOn':
      return t('devices.activity.remoteAccessOn');
    case 'remoteAccessOff':
      return t('devices.activity.remoteAccessOff');
  }
}

/** A tunnel setting's stored value, as its own control names it. */
export function settingValueText(t: TFunction, setting: TunnelSetting, raw: string): string {
  switch (setting) {
    case 'protocol':
      return raw === 'auto' ? t('remoteAccess.protocolAuto') : raw === 'quic' ? 'QUIC' : raw === 'http2' ? 'HTTP/2' : raw;
    case 'ipFamily':
      return raw === 'auto' ? t('remoteAccess.ipAuto') : raw === '4' ? t('remoteAccess.ipV4') : raw === '6' ? t('remoteAccess.ipV6') : raw;
    case 'outbound':
      return raw || t('remoteAccess.outboundSystem');
  }
}

const settingNameKeys = {
  protocol: 'remoteAccess.protocol',
  ipFamily: 'remoteAccess.ipFamily',
  outbound: 'remoteAccess.outboundInterface',
} as const satisfies Record<TunnelSetting, TranslationKey>;
export const settingName = (t: TFunction, setting: TunnelSetting) => t(settingNameKeys[setting]);

/** The devices a rename lists before it happens: the viewer's own, each with how to sign out there. */
export const renameDevices = (devices: Device[]): RenameDevice[] => devices
  .filter((each) => each.group === 'mine')
  .map((each) => ({
    id: each.id,
    name: each.name,
    kind: each.client.kind === 'homeScreen' ? 'homeScreen' : each.kind,
    self: each.self,
    pushOnly: each.pushOnly,
  }));

export { instanceUrl };

/** Who said yes. */
export const recordYes = (t: TFunction, record: DeviceRecord): string | null => {
  const { yes } = record;
  if (!yes) return null;
  if (yes.by === 'device') return t('devices.guard.yesBy.device', { device: yes.device ?? t('devices.kindName.other') });
  if (yes.by === 'passkey') return t('devices.guard.yesBy.passkey');
  return t(yes.by === 'host' ? 'devices.guard.yesBy.host' : 'devices.guard.yesBy.guardOn');
};

/** A time that is still to come: today's by its hour, a later day's with its date. */
export const untilText = (t: TFunction, language: string, iso: string): string => {
  const parts = timeParts(iso, language);
  if (!parts) return iso;
  const sameDay = new Date(parts.at).toDateString() === new Date(Date.now()).toDateString();
  return sameDay ? t('devices.time.today', { time: parts.time }) : t('devices.time.dated', { date: parts.date, time: parts.time });
};

/** What the question about a new device is headed with. */
export const knockTitle = (t: TFunction, account: string, other: boolean) =>
  other ? t('devices.guard.card.titleOther', { account }) : t('devices.guard.card.title');
