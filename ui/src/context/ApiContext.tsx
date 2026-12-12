import React, { createContext, useContext, useEffect, useMemo } from 'react';
import { useTranslation } from 'react-i18next';
import { createBotsAgentsApi, type BotsAgentsApi } from '../lib/api/domains/botsAgentsApi';
import { createHarnessApi, type HarnessApi } from '../lib/api/domains/harnessApi';
import { createModelsApi, type ModelsApi } from '../lib/api/domains/modelsApi';
import { createProjectsApi, type ProjectsApi } from '../lib/api/domains/projectsApi';
import { createSessionsApi, type SessionsApi } from '../lib/api/domains/sessionsApi';
import { createSettingsApi, type SettingsApi } from '../lib/api/domains/settingsApi';
import { createShowPagesApi, type ShowPagesApi } from '../lib/api/domains/showPagesApi';
import { createSystemApi, type SystemApi } from '../lib/api/domains/systemApi';
import { createVaultApi, type VaultApi } from '../lib/api/domains/vaultApi';
import { createApiTransport } from '../lib/api/transport';
import type { WorkbenchEventHandlers } from '../lib/api/types';
import { createWorkbenchEventsController } from '../lib/api/workbenchEvents';
import { useLatestRef } from '../lib/useLatestRef';
import { useToast } from './ToastContext';

export { ApiError, INBOX_READ_CACHE_TTL_MS } from '../lib/api/transport';
export type * from '../lib/api/types';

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
