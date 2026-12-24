import type { ReactNode } from 'react';

import { PendingDeviceRequestsContext, usePendingDeviceRequestsSource } from './PendingDeviceRequestsContext';

export const PendingDeviceRequestsProvider = ({ children }: { children: ReactNode }) => {
  const value = usePendingDeviceRequestsSource();
  return (
    <PendingDeviceRequestsContext.Provider value={value}>
      {children}
    </PendingDeviceRequestsContext.Provider>
  );
};
