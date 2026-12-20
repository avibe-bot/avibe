import { useInstanceAuthorization } from '@/context/InstanceAuthorizationContext';

/**
 * Single source of truth for whether the `session-whiteboard` surface is on for this browser.
 * Reads the optional `session_whiteboard` flag plumbed from `/api/session` through
 * `InstanceAuthorizationContext` (absent -> false, making zero extra requests when off).
 */
export function useWhiteboardEnabled(): boolean {
  return useInstanceAuthorization().sessionWhiteboard === true;
}
