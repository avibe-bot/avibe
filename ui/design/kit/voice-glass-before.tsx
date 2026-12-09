// Temporary BEFORE (rc10) overlay style wrapper used solely to capture side-by-side
// Chromium vs WebKit proof screenshots of the rc10 defect before merging. Removed prior to merge.
import { useEffect, useRef, type ReactNode } from 'react';

export function Rc10VoiceGlassBefore({ children }: { children: ReactNode }) {
  const hostRef = useRef<HTMLDivElement | null>(null);
  useEffect(() => {
    const root = hostRef.current;
    if (!root) return undefined;
    const apply = () => {
      const dialog = root.querySelector<HTMLElement>('[role="dialog"]');
      if (dialog) dialog.style.overflow = 'hidden';
      root.querySelectorAll<HTMLElement>('[data-voice-target]').forEach((el) => {
        el.style.isolation = 'isolate';
        const halo = el.querySelector<HTMLElement>('.voice-target-halo');
        if (halo) {
          halo.style.zIndex = '-1';
          halo.style.inset = '-10px';
          halo.style.background = 'color-mix(in srgb, var(--background) 44%, transparent)';
          halo.style.backdropFilter = 'blur(5px)';
          (halo.style as unknown as Record<string, string>).webkitBackdropFilter = 'blur(5px)';
          const mask = 'radial-gradient(closest-side, #000 74%, rgb(0 0 0 / 0.8) 81%, rgb(0 0 0 / 0.44) 88%, rgb(0 0 0 / 0.14) 94%, transparent 100%)';
          halo.style.maskImage = mask;
          (halo.style as unknown as Record<string, string>).webkitMaskImage = mask;
        }
        const face = halo?.nextElementSibling as HTMLElement | null;
        const target = el.dataset.voiceTarget;
        if (face) {
          face.style.backdropFilter = 'blur(12px)';
          (face.style as unknown as Record<string, string>).webkitBackdropFilter = 'blur(12px)';
          if (target === 'send') {
            face.style.background = 'var(--mint-soft)';
            face.style.border = '2px solid var(--mint)';
            face.style.boxShadow = 'var(--shadow-glow-md-mint)';
          } else {
            face.style.background = 'color-mix(in srgb, var(--popover) 25%, transparent)';
            face.style.border = '1px solid var(--border-strong)';
            face.style.boxShadow = '0 1px 2px 0 rgb(0 0 0 / 0.05)';
          }
        }
      });
    };
    apply();
    const observer = new MutationObserver(apply);
    observer.observe(root, { childList: true, subtree: true });
    return () => observer.disconnect();
  }, []);
  return <div ref={hostRef} className="contents">{children}</div>;
}
