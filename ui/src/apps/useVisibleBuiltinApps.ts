import { useMemo } from 'react';

import type { InstanceCapabilities } from '@/context/ApiContext';
import { useInstanceAuthorization } from '@/context/InstanceAuthorizationContext';
import { useModelHubCapability } from '@/components/settings/models/useModelHubCapability';
import { APP_LIST, type AppDefinition, type AppId } from './registry';

export interface BuiltinAppAccess {
  canManageInstance: boolean;
  modelHubEnabled: boolean;
  canUseFiles?: boolean;
  canUseTerminal?: boolean;
  canUseShowPages?: boolean;
}

/**
 * Whether the caller's instance capabilities permit mounting or opening the
 * given app window. Used both for built-in app listings and to filter restored
 * or live workbench windows when a caller's role is narrowed (e.g. Editor -> Viewer).
 */
export function isAppAllowedForCapabilities(
  appId: AppId,
  capabilities: Pick<
    InstanceCapabilities,
    'can_manage_instance' | 'can_use_files' | 'can_use_terminal' | 'can_use_show_pages'
  >,
): boolean {
  const canManageInstance = capabilities.can_manage_instance;
  const canUseFiles = capabilities.can_use_files !== false;
  const canUseTerminal = capabilities.can_use_terminal !== false;
  const canUseShowPages = capabilities.can_use_show_pages !== false;
  switch (appId) {
    case 'files':
    case 'editor':
    case 'preview':
      return canUseFiles;
    case 'terminal':
      return canUseTerminal;
    case 'showpage':
      return canUseShowPages;
    case 'models':
      return canManageInstance;
    case 'library':
      return canUseShowPages || canUseFiles || canUseTerminal || canManageInstance;
  }
}

/**
 * Filter built-in apps by the current user's authorization and backend feature
 * capabilities. Kept pure so visibility rules are shared and unit-testable.
 */
export function filterVisibleBuiltinApps(
  apps: readonly AppDefinition[],
  access: BuiltinAppAccess,
): AppDefinition[] {
  const capabilities = {
    can_manage_instance: access.canManageInstance,
    can_use_files: access.canUseFiles ?? true,
    can_use_terminal: access.canUseTerminal ?? true,
    can_use_show_pages: access.canUseShowPages ?? true,
  };
  return apps.filter((app) => {
    if (app.ownerOnly && !access.canManageInstance) return false;
    if (app.id === 'models' && !access.modelHubEnabled) return false;
    return isAppAllowedForCapabilities(app.id, capabilities);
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
  const canUseFiles = capabilities.can_use_files !== false;
  const canUseTerminal = capabilities.can_use_terminal !== false;
  const canUseShowPages = capabilities.can_use_show_pages !== false;
  const hubReady = modelHubEnabled === true;
  return useMemo(
    () =>
      filterVisibleBuiltinApps(APP_LIST, {
        canManageInstance,
        modelHubEnabled: hubReady,
        canUseFiles,
        canUseTerminal,
        canUseShowPages,
      }),
    [canManageInstance, hubReady, canUseFiles, canUseTerminal, canUseShowPages],
  );
}

export function useVisibleBuiltinAppIds(): string[] {
  const apps = useVisibleBuiltinApps();
  return useMemo(() => apps.map((app) => app.id), [apps]);
}
