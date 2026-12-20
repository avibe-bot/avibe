// Raises one toast through the product's own provider, for a frame whose toast no shipped control
// raises yet (ui/design: desktop/takeover/finished).
import { useEffect, useRef } from 'react';
import { useTranslation } from 'react-i18next';

import { useToast } from '@/context/ToastContext';

import { takeoverCopy } from './copy';

export function TakeoverFinishedToast() {
  const { i18n } = useTranslation();
  const { showToast } = useToast();
  const message = takeoverCopy(i18n.language).offered.finished;
  const raised = useRef(false);
  useEffect(() => {
    // Once: StrictMode runs the effect twice, and the provider would stack the two.
    if (raised.current) return;
    raised.current = true;
    showToast(message, 'success');
  }, [message, showToast]);
  return null;
}
