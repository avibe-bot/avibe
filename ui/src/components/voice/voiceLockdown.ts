import { hasDesktopNativeVoiceCapture } from '@/lib/desktopShell';
import { isLockdownMode } from '@/lib/lockdownMode';
import { hasNativeVoiceCapture } from '@/lib/native';

/**
 * True when Lockdown Mode stops this browser page from recording and no native
 * Avibe App (iOS or macOS Desktop) is taking over microphone capture.
 */
export function isBrowserVoiceBlockedByLockdown(): boolean {
  return isLockdownMode() && !hasNativeVoiceCapture() && !hasDesktopNativeVoiceCapture();
}
