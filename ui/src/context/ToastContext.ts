import { createContext, useContext } from 'react';

import type { ToastAction } from './toastCoalesce';

export type ToastType = 'success' | 'error' | 'warning';

export type ToastDismissReason = 'timeout' | 'dismiss' | 'replace';

export type ToastOptions = {
  /** Replace any active toast with the same key in place instead of stacking or counting repeats. */
  replaceKey?: string;
  /** How long a plain toast (one without an action) stays, in ms; unset keeps the default 3 s. */
  durationMs?: number;
  /** Called once when this toast leaves by timeout, close/swipe, or replacement (never on action click or unmount). */
  onDismiss?: (reason: ToastDismissReason) => void;
};

interface ToastContextType {
  showToast: (message: string, type?: ToastType, action?: ToastAction, options?: ToastOptions) => (() => void) | void;
}

export const ToastContext = createContext<ToastContextType | null>(null);

export const useToast = () => {
  const context = useContext(ToastContext);
  if (!context) {
    throw new Error('useToast must be used within a ToastProvider');
  }
  return context;
};
