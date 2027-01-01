import { useEffect, useEffectEvent, useRef } from 'react';

import { setNativeAccountActionAvailable } from './native';
import { useNativePresentationCapability } from './useNativePresentationCapability';

export function useNativeAccountActionRegistration(available: boolean): void {
  const hasAccountPresentation = useNativePresentationCapability('accountPresentation', 2);
  const pageActiveRef = useRef(true);
  const publishAvailability = useEffectEvent((pageActive: boolean) => {
    void setNativeAccountActionAvailable(pageActive && available);
  });

  useEffect(() => {
    if (!hasAccountPresentation) return undefined;

    const handlePageHide = () => {
      pageActiveRef.current = false;
      publishAvailability(false);
    };
    const handlePageShow = () => {
      pageActiveRef.current = true;
      publishAvailability(true);
    };

    window.addEventListener('pagehide', handlePageHide);
    window.addEventListener('pageshow', handlePageShow);
    return () => {
      window.removeEventListener('pagehide', handlePageHide);
      window.removeEventListener('pageshow', handlePageShow);
      void setNativeAccountActionAvailable(false);
    };
  }, [hasAccountPresentation]);

  useEffect(() => {
    if (hasAccountPresentation) publishAvailability(pageActiveRef.current);
  }, [available, hasAccountPresentation]);
}
