import { isDesktopShell } from '@/lib/desktopShell';
import { isLockdownMode } from '@/lib/lockdownMode';
import { isNativeShell } from '@/lib/native';

/**
 * True when Lockdown Mode stops this browser page from recording and the page
 * is not running inside an Avibe App shell (iOS or Desktop, even on an older
 * shell version without native voice capture).
 */
export function isBrowserVoiceBlockedByLockdown(): boolean {
  return isLockdownMode() && !isNativeShell() && !isDesktopShell();
}
