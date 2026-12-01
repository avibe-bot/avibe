import { isDesktopShell } from './desktopShell';

/** macOS `AVCaptureDevice.authorizationStatus(for: .audio)` snapshot injected by
 *  the Desktop shell at document start (top frame only). Absent on non-macOS
 *  Desktop, older shells, or when the status could not be read. */
export type DesktopMicAuthorization = 'authorized' | 'denied' | 'restricted' | 'notDetermined';

declare global {
  interface Window {
    /** Read-only macOS microphone authorization snapshot set by Desktop at document start. */
    readonly __AVIBE_DESKTOP_MIC__?: DesktopMicAuthorization;
  }
}

// Once getUserMedia is refused on this page (macOS withdrew the grant after the
// window was created), the document-start snapshot is stale for the rest of
// this page's life.
let markerIgnored = false;

/** True when running inside the Desktop shell, macOS reported microphone
 *  authorization as `'authorized'` at document start, and this page has not
 *  observed a refusal since. Any other value, absence, or non-Desktop host
 *  returns false. */
export function isDesktopMicAuthorized(): boolean {
  if (markerIgnored || !isDesktopShell()) return false;
  return window.__AVIBE_DESKTOP_MIC__ === 'authorized';
}

/** Ignore the document-start Desktop microphone marker for the rest of this
 *  page's life after a not-allowed getUserMedia refusal. */
export function ignoreDesktopMicAuthorization(): void {
  markerIgnored = true;
}
