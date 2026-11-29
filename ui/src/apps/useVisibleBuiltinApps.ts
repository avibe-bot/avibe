import { useMemo } from 'react';

import { useInstanceAuthorization } from '@/context/InstanceAuthorizationContext';
import { useModelHubCapability } from '@/components/settings/models/useModelHubCapability';
import { APP_LIST, type AppDefinition } from './registry';

export interface BuiltinAppAccess {
  canManageInstance: boolean;
  modelHubEnabled: boolean;
}

/**
 * Filter built-in apps by the current user's authorization and backend feature
 * capabilities. Kept pure so visibility rules are shared and unit-testable.
 */
export function filterVisibleBuiltinApps(
  apps: readonly AppDefinition[],
  access: BuiltinAppAccess,
): AppDefinition[] {
  return apps.filter((app) => {
    if (app.ownerOnly && !access.canManageInstance) return false;
    if (app.id === 'models' && !access.modelHubEnabled) return false;
    return true;
  });
}

/**
 * The built-in apps available to the current user after applying authorization
 * and backend capability gates (e.g. Model Hub requires Instance Owner + enabled
 * Model Hub capability).
 */
export function useVisibleBuiltinApps(): AppDefinition[] {
  const { capabilities } = useInstanceAuthorization();
  const modelHubEnabled = useModelHubCapability();
  const canManageInstance = capabilities.can_manage_instance;
  const hubReady = modelHubEnabled === true;
  return useMemo(
    () => filterVisibleBuiltinApps(APP_LIST, { canManageInstance, modelHubEnabled: hubReady }),
    [canManageInstance, hubReady],
  );
}

export function useVisibleBuiltinAppIds(): string[] {
  const apps = useVisibleBuiltinApps();
  return useMemo(() => apps.map((app) => app.id), [apps]);
}
