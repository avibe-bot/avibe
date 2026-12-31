// A new device waits for a yes, or stopped waiting. The event stream says only that there was a change, and says it once
// more when a page connects while somebody waits; who it is, and whether this reader may answer, is `/api/devices/waiting`'s.
export const DEVICES_WAITING_EVENT = 'avibe.devices-waiting';

let announced = false;
/** Whether it was said before anybody listened. */
export const devicesWaitingAnnounced = (): boolean => announced;

export function announceDevicesWaiting(): void {
  announced = true;
  window.dispatchEvent(new Event(DEVICES_WAITING_EVENT));
}
