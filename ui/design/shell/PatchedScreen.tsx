import { type ReactNode, useLayoutEffect, useRef, useState } from 'react';
import { createPortal } from 'react-dom';

/** `replace`: the pieces stand where the shipped element stood, and that element is not shown. */
export type PatchPlace = 'prepend' | 'append' | 'before' | 'after' | 'replace';

export interface Patch {
  key: string;
  /** The shipped element the pieces go next to. */
  find: (root: HTMLElement) => Element | null;
  place: PatchPlace;
  /** Classes of the element that holds the pieces. */
  className?: string;
  node: ReactNode;
}

/**
 * Draws a proposal inside a shipped page without redrawing the page: the page renders whole from its own
 * components, and each patch finds one place in it and puts the proposed pieces there. A page that offers a
 * proposal slot or a `copy` fixture for the change should use that instead; this is for a page that has
 * neither. Patches are looked up only inside this wrapper, and re-applied when the shipped page re-renders.
 * A proposal that takes a shipped part away says so with `replace`: the part stays in the page, unshown,
 * and the rest of the page still renders from its own components.
 */
export function PatchedScreen({ children, patches }: { children: ReactNode; patches: Patch[] }) {
  const rootRef = useRef<HTMLDivElement>(null);
  const latest = useRef(patches);
  const placed = useRef<Record<string, HTMLElement>>({});
  const replaced = useRef<Set<HTMLElement | SVGElement>>(new Set());
  const [hosts, setHosts] = useState<Record<string, HTMLElement>>({});

  useLayoutEffect(() => {
    latest.current = patches;
  });

  useLayoutEffect(() => {
    const root = rootRef.current;
    if (!root) return;
    const apply = () => {
      const next = { ...placed.current };
      let changed = false;
      for (const patch of latest.current) {
        if (next[patch.key]?.isConnected) continue;
        const target = patch.find(root);
        if (!target) continue;
        const host = document.createElement('div');
        host.dataset.patch = patch.key;
        host.className = patch.className ?? '';
        if (patch.place === 'prepend') target.prepend(host);
        else if (patch.place === 'append') target.append(host);
        else if (patch.place === 'after') target.after(host);
        else target.before(host);
        if (patch.place === 'replace' && (target instanceof HTMLElement || target instanceof SVGElement)) {
          // `hidden` is an HTML attribute; a drawing (an icon) leaves by its display.
          if (target instanceof HTMLElement) target.hidden = true;
          else target.style.display = 'none';
          replaced.current.add(target);
        }
        next[patch.key] = host;
        changed = true;
      }
      if (changed) {
        placed.current = next;
        setHosts(next);
      }
    };
    apply();
    const observer = new MutationObserver(apply);
    observer.observe(root, { childList: true, subtree: true });
    return () => {
      observer.disconnect();
      for (const host of Object.values(placed.current)) host.remove();
      for (const target of replaced.current) {
        if (target instanceof HTMLElement) target.hidden = false;
        else target.style.display = '';
      }
      replaced.current = new Set();
      placed.current = {};
    };
  }, []);

  return (
    <div ref={rootRef} className="relative h-full">
      {children}
      {patches.map((patch) => (hosts[patch.key] ? createPortal(patch.node, hosts[patch.key], patch.key) : null))}
    </div>
  );
}
