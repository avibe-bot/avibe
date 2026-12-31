import { useCallback, useEffect, useRef } from 'react';
import {
  hasNativeCapability,
  nativeLiveActivityObserve,
  type NativeLiveActivityAvatar,
  type NativeLiveActivityObservation,
} from './native';

/** The App owns activity lifetime; the page only reports the conversation on screen. */
export function useLiveActivityObservation(observation: NativeLiveActivityObservation) {
  const supported = hasNativeCapability('lockScreenProgress') || hasNativeCapability('turnObservation');
  const partnerSupported = hasNativeCapability('lockScreenProgress', 2);
  const last = useRef<string | null>(null);
  const send = useCallback((next: NativeLiveActivityObservation) => {
    if (!supported) return;
    const key = JSON.stringify(next);
    if (key === last.current) return;
    last.current = key;
    void nativeLiveActivityObserve(next).catch((error: unknown) => {
      console.warn('Live Activity observation was not delivered', error);
    });
  }, [supported]);
  const { sessionId } = observation;
  const agentName = sessionId === null ? null : observation.agentName;
  const sessionTitle = sessionId === null ? null : observation.sessionTitle;
  const running = sessionId === null ? false : observation.running;
  const partner = sessionId === null ? false : Boolean(observation.partner);
  const avatar: NativeLiveActivityAvatar = sessionId === null ? null : (observation.avatar ?? null);
  const avatarKey = partnerSupported ? JSON.stringify(avatar) : '';
  useEffect(() => {
    if (sessionId === null) {
      send({ sessionId: null });
      return;
    }
    send(
      partnerSupported
        ? { sessionId, agentName: agentName!, sessionTitle, running, partner, avatar }
        : { sessionId, agentName: agentName!, sessionTitle, running },
    );
  // avatarKey captures deep equality for the small avatar object so re-renders with fresh object identity stay silent.
  // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [send, partnerSupported, sessionId, agentName, sessionTitle, running, partner, avatarKey]);
  useEffect(() => () => send({ sessionId: null }), [send]);
}
