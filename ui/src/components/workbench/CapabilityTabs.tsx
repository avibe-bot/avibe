import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { Link, useLocation } from 'react-router-dom';
import { useTranslation } from 'react-i18next';
import clsx from 'clsx';

import { useInstanceAuthorization } from '../../context/InstanceAuthorizationContext';
import { visibleAbilityEntries } from '../../lib/abilityEntries';

// Mobile-only capability sub-tab strip. On desktop these four entries live in
// WorkbenchSidebar; on mobile the 能力 (Capabilities) bottom tab lands on an
// ability page and this strip switches between 智能 / 通讯录 / 技能 / 保险库.
export const CapabilityTabs: React.FC = () => {
  const { t, i18n } = useTranslation();
  const { pathname } = useLocation();
  const scrollerRef = useRef<HTMLDivElement | null>(null);
  const activeTabRef = useRef<HTMLAnchorElement | null>(null);
  const [fade, setFade] = useState({ left: false, right: false });
  const { capabilities } = useInstanceAuthorization();
  const tabs = useMemo(() => visibleAbilityEntries(capabilities), [capabilities]);

  const updateFade = useCallback(() => {
    const el = scrollerRef.current;
    if (!el) return;
    const left = el.scrollLeft > 2;
    const right = el.scrollLeft + el.clientWidth < el.scrollWidth - 2;
    setFade((prev) => (prev.left === left && prev.right === right ? prev : { left, right }));
  }, []);

  useEffect(() => {
    activeTabRef.current?.scrollIntoView?.({ block: 'nearest', inline: 'nearest' });
    updateFade();
  }, [pathname, tabs.length, i18n.language, updateFade]);

  useEffect(() => {
    const el = scrollerRef.current;
    if (!el) return;
    let active = true;
    let observer: ResizeObserver | null = null;
    if (typeof ResizeObserver !== 'undefined') {
      observer = new ResizeObserver(updateFade);
      observer.observe(el);
      for (const child of Array.from(el.children)) observer.observe(child);
    }
    void document.fonts?.ready?.then(() => {
      if (active) updateFade();
    });
    return () => {
      active = false;
      observer?.disconnect();
    };
  }, [tabs.length, updateFade]);

  if (tabs.length === 0) return null;

  const fadeClass = fade.left && fade.right
    ? 'capability-tabs-fade-both'
    : fade.right
      ? 'capability-tabs-fade-right'
      : fade.left
        ? 'capability-tabs-fade-left'
        : undefined;

  return (
    <div
      ref={scrollerRef}
      onScroll={updateFade}
      className={clsx(
        '-mx-4 flex scroll-px-4 gap-2 overflow-x-auto px-4 pb-0.5 [scrollbar-width:none] [&::-webkit-scrollbar]:hidden md:hidden',
        fadeClass,
      )}
    >
      {tabs.map((entry) => {
        const Icon = entry.icon;
        const active = entry.matchesPath(pathname);
        return (
          <Link
            key={entry.id}
            ref={active ? activeTabRef : undefined}
            to={entry.to}
            aria-current={active ? 'page' : undefined}
            className={clsx(
              'flex shrink-0 items-center gap-1.5 rounded-full border px-3.5 py-1.5 text-[12.5px] font-medium transition',
              active ? 'border-mint/40 bg-mint-soft text-mint-ink' : 'border-edge text-muted bg-field',
            )}
          >
            <Icon className="size-3.5" />
            <span>{t(entry.labelKey)}</span>
          </Link>
        );
      })}
    </div>
  );
};
