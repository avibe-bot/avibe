// Soft-keyboard visualViewport tracking for phone Context Rewrite sheets and pinned SaveBar.
// Mirrors useViewportHeightVar.ts & useIosKeyboardInset.ts so iOS Safari (where 100dvh stays full
// height while visualViewport shrinks) and native WKWebView (keyboardResizesViewport) both keep
// focused fields, sheet actions, and the bottom SaveBar above the soft keyboard.
import { useEffect, useState } from 'react';

import { hasNativeCapability } from '@/lib/native';
import { isSoftKeyboardOpen } from '@/lib/softKeyboard';

export interface KeyboardViewportMetrics {
  /** Pixels the soft keyboard overlaps the layout viewport bottom (iOS Safari). */
  bottomOffset: number;
  /** Visible viewport height (px) while a soft keyboard shrinks visualViewport. */
  visibleHeight: number | null;
}

const IDLE_VIEWPORT: KeyboardViewportMetrics = { bottomOffset: 0, visibleHeight: null };

function readKeyboardViewport(): KeyboardViewportMetrics {
  const vv = window.visualViewport;
  if (!vv) return IDLE_VIEWPORT;
  const scale = vv.scale || 1;
  // Ignore pinch-zoom without a soft keyboard (mirrors useViewportHeightVar.ts).
  if (scale > 1 && !isSoftKeyboardOpen()) return IDLE_VIEWPORT;

  const layoutHeight = window.innerHeight;
  const shrunk = vv.height * scale < layoutHeight - 40;
  if (!shrunk) return IDLE_VIEWPORT;

  const visibleHeight = Math.round(vv.height);
  const bottomOffset = hasNativeCapability('keyboardResizesViewport')
    ? 0
    : Math.max(0, Math.round(layoutHeight - (vv.offsetTop + vv.height)));
  return { bottomOffset, visibleHeight };
}

export function usePhoneKeyboardViewport(): KeyboardViewportMetrics {
  const [metrics, setMetrics] = useState<KeyboardViewportMetrics>(IDLE_VIEWPORT);

  useEffect(() => {
    const vv = window.visualViewport;
    if (!vv) return;
    let raf = 0;
    const sync = () => {
      raf = 0;
      const next = readKeyboardViewport();
      setMetrics((prev) =>
        prev.bottomOffset === next.bottomOffset && prev.visibleHeight === next.visibleHeight
          ? prev
          : next,
      );
    };
    const schedule = () => {
      if (raf) return;
      raf = window.requestAnimationFrame(sync);
    };
    schedule();
    vv.addEventListener('resize', schedule);
    vv.addEventListener('scroll', schedule);
    window.addEventListener('resize', schedule);
    return () => {
      if (raf) window.cancelAnimationFrame(raf);
      vv.removeEventListener('resize', schedule);
      vv.removeEventListener('scroll', schedule);
      window.removeEventListener('resize', schedule);
    };
  }, []);

  return metrics;
}
