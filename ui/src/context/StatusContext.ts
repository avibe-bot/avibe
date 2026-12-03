import { createContext, useContext } from 'react';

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

interface StatusContextType {
  status: RuntimeStatus;
  health: boolean;
  refreshStatus: () => Promise<RuntimeStatus | null>;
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
