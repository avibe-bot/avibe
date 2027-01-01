import { useSyncExternalStore } from 'react';

import { hasNativeCapability, watchNativeCompatibilityReady } from './native';

const subscribe = (changed: () => void) => watchNativeCompatibilityReady(changed) ?? (() => {});
const noServerBridge = () => false;

export function useNativePresentationCapability(
  capability: 'accountPresentation' | 'instancePresentation',
  minimumVersion = 1,
): boolean {
  return useSyncExternalStore(subscribe, () => hasNativeCapability(capability, minimumVersion), noServerBridge);
}
