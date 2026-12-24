import type { ReactNode } from 'react';

import { PendingVaultRequestsContext, usePendingVaultRequestsSource } from './PendingVaultRequestsContext';

export const PendingVaultRequestsProvider = ({ children }: { children: ReactNode }) => {
  const value = usePendingVaultRequestsSource();
  return (
    <PendingVaultRequestsContext.Provider value={value}>
      {children}
    </PendingVaultRequestsContext.Provider>
  );
};
