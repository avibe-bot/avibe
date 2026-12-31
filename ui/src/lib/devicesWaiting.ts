// A new device waits for a yes, or stopped waiting. The event stream says only that there was a change, and says it once
// more when a page connects while somebody waits; who it is, and whether this reader may answer, is `/api/devices/waiting`'s.
import { useSyncExternalStore } from 'react';

export const DEVICES_WAITING_EVENT = 'avibe.devices-waiting';

let announced = 0;
const listen = (heard: () => void) => {
  window.addEventListener(DEVICES_WAITING_EVENT, heard);
  return () => window.removeEventListener(DEVICES_WAITING_EVENT, heard);
};
/** How often it was said on this page: also before, or while, the first of those who ask was being drawn. */
export const useDevicesWaitingAnnounced = (): number => useSyncExternalStore(listen, () => announced);

export function announceDevicesWaiting(): void {
  announced += 1;
  window.dispatchEvent(new Event(DEVICES_WAITING_EVENT));
}
