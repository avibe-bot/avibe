import { createContext, useContext } from 'react';
import type { ServiceReadiness } from '../lib/useServiceReadiness';

export interface InsufficientDiskSpaceRefusal {
  kind: 'insufficient_disk_space';
  need_bytes: number;
  path: string;
  nothing_changed: boolean;
}

export type StartupRefusal = InsufficientDiskSpaceRefusal;

export interface RuntimeStatus {
  state?: string;
  last_action?: string;
  startup_refusal?: StartupRefusal | null;
  [key: string]: any;
}

export interface StatusContextType {
  status: RuntimeStatus;
  health: boolean;
  /** Readiness state derived from /status, /health (`phase: database_migrating`), and /ready. */
  readiness?: ServiceReadiness;
  refreshStatus: () => Promise<RuntimeStatus | null>;
  /** Wake the poller at fast cadence right after an upgrade/restart trigger. */
  notifyRestarting?: () => void;
  control: (action: string, payload?: any) => Promise<any>;
  /** Active service control action in flight (e.g. 'start', 'stop', 'restart'), shared across Settings and sidebar controls. */
  controlPending?: string | null;
}

export const StatusContext = createContext<StatusContextType | undefined>(undefined);

export const useStatus = () => {
  const context = useContext(StatusContext);
  if (!context) {
    throw new Error('useStatus must be used within a StatusProvider');
  }
  return context;
};
