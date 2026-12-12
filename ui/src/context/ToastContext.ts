import { createContext, useContext } from 'react';

import type { ToastAction } from './toastCoalesce';

export type ToastType = 'success' | 'error' | 'warning';

export type ToastOptions = {
  /** Replace any active toast with the same key in place instead of stacking or counting repeats. */
  replaceKey?: string;
};

interface ToastContextType {
  showToast: (message: string, type?: ToastType, action?: ToastAction, options?: ToastOptions) => void;
}

export const ToastContext = createContext<ToastContextType | null>(null);

export const useToast = () => {
  const context = useContext(ToastContext);
  if (!context) {
    throw new Error('useToast must be used within a ToastProvider');
  }
  return context;
};
