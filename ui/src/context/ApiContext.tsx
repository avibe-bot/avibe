import React, { createContext, useContext, useEffect, useMemo } from 'react';
import { useTranslation } from 'react-i18next';
import { createBotsAgentsApi, type BotsAgentsApi } from '../lib/apiClient/domains/botsAgentsApi';
import { createHarnessApi, type HarnessApi } from '../lib/apiClient/domains/harnessApi';
import { createModelsApi, type ModelsApi } from '../lib/apiClient/domains/modelsApi';
import { createProjectsApi, type ProjectsApi } from '../lib/apiClient/domains/projectsApi';
import { createSessionsApi, type SessionsApi } from '../lib/apiClient/domains/sessionsApi';
import { createSettingsApi, type SettingsApi } from '../lib/apiClient/domains/settingsApi';
import { createShowPagesApi, type ShowPagesApi } from '../lib/apiClient/domains/showPagesApi';
import { createSystemApi, type SystemApi } from '../lib/apiClient/domains/systemApi';
import { createVaultApi, type VaultApi } from '../lib/apiClient/domains/vaultApi';
import { createApiTransport } from '../lib/apiClient/transport';
import type { WorkbenchEventHandlers } from '../lib/apiClient/types';
import { createWorkbenchEventsController } from '../lib/apiClient/workbenchEvents';
import { useLatestRef } from '../lib/useLatestRef';
import { useToast } from './ToastContext';

export { ApiError, INBOX_READ_CACHE_TTL_MS } from '../lib/apiClient/transport';
export type * from '../lib/apiClient/types';

export type ApiContextType =
  & SettingsApi
  & SystemApi
  & ShowPagesApi
  & ModelsApi
  & ProjectsApi
  & SessionsApi
  & BotsAgentsApi
  & VaultApi
  & HarnessApi
  & {
    connectWorkbenchEvents: (handlers: WorkbenchEventHandlers) => () => void;
  };

const ApiContext = createContext<ApiContextType | undefined>(undefined);

export const useApi = () => {
  const context = useContext(ApiContext);
  if (!context) {
    throw new Error('useApi must be used within ApiProvider');
  }
  return context;
};

export const ApiProvider: React.FC<{ children: React.ReactNode }> = ({ children }) => {
  const { showToast } = useToast();
  // Read through a ref, never a memo dependency: `t` is replaced on every language
  // change, and a value memoized on it handed every `useApi()` consumer a new
  // identity and re-ran their effects (AuthGuard's setup check unmounted the
  // wizard back to its first screen). Messages are localized when produced.
  const { t } = useTranslation();
  const tRef = useLatestRef(t);

  // ``useMemo`` is load-bearing here, not a perf tweak. Without it,
  // ``ApiProvider`` produces a fresh ``value`` object on every render
  // — including the renders triggered by ToastProvider's state
  // updates above us in the tree. Each new ``value`` flips the
  // identity of ``api`` for every ``useApi()`` consumer, so any
  // ``useEffect(..., [api])`` re-runs on every toast.
  //
  // ``showToast`` is stable (``useCallback`` in ToastContext) and
  // ``t`` is read through ``tRef``, so neither invalidates the value: a
  // language switch keeps ``api`` as it is.
  const runtime = useMemo(() => {
    const transport = createApiTransport({ showToast, tRef });
    let emitLocalSessionActivity: Parameters<typeof createSessionsApi>[0]['emitLocalSessionActivity'] = () => {};
    const sessions = createSessionsApi({
      transport,
      emitLocalSessionActivity: (data) => emitLocalSessionActivity(data),
    });
    transport.setClearSessionDraftCaches(sessions.clearSessionDraftCaches);

    const workbenchEvents = createWorkbenchEventsController({
      transport,
      clearSessionDraftCaches: sessions.clearSessionDraftCaches,
      syncSessionDrafts: sessions.syncSessionDrafts,
    });
    emitLocalSessionActivity = workbenchEvents.emitLocalSessionActivity;

    const value: ApiContextType = {
      ...createSettingsApi(transport),
      ...createSystemApi({ transport, readAuthSession: workbenchEvents.readAuthSession }),
      ...createShowPagesApi(transport),
      ...createModelsApi(transport),
      ...createProjectsApi(transport),
      ...sessions.api,
      ...createBotsAgentsApi(transport),
      ...createVaultApi(transport),
      ...createHarnessApi(transport),
      connectWorkbenchEvents: workbenchEvents.connectWorkbenchEvents,
    };

    const mount = () => {
      const unmountDrafts = sessions.mountDraftSignOutLifecycle();
      const unmountEvents = workbenchEvents.mount();
      return () => {
        unmountDrafts();
        unmountEvents();
      };
    };

    return { value, mount };
  }, [showToast, tRef]);

  useEffect(() => runtime.mount(), [runtime]);

  return <ApiContext.Provider value={runtime.value}>{children}</ApiContext.Provider>;
};
