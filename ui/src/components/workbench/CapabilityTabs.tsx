import { useCallback, useEffect, useRef, useState } from 'react';
import { NavLink, useLocation } from 'react-router-dom';
import { useTranslation } from 'react-i18next';
import { Activity, Bot, KeyRound, WandSparkles } from 'lucide-react';
import clsx from 'clsx';
import { useInstanceAuthorization } from '../../context/InstanceAuthorizationContext';

const TABS = [
  { to: '/agents', icon: Bot, key: 'workbench.modules.agents.title' },
  { to: '/skills', icon: WandSparkles, key: 'workbench.modules.skills.title' },
  { to: '/harness', icon: Activity, key: 'workbench.modules.harness.title' },
  { to: '/vaults', icon: KeyRound, key: 'workbench.modules.vaults.title' },
] as const;

// Mobile-only capability sub-tab strip. On desktop these capabilities live in
// the WorkbenchSidebar; on mobile the 能力 (Capabilities) bottom tab lands on
// a capability page and this strip switches between Agents / Skills / Harness /
// Vaults (ui/design: agents/agents-page/phone).
export const CapabilityTabs: React.FC = () => {
  const { t, i18n } = useTranslation();
  const { pathname } = useLocation();
  const scrollerRef = useRef<HTMLDivElement | null>(null);
  const activeTabRef = useRef<HTMLAnchorElement | null>(null);
  const [fade, setFade] = useState({ left: false, right: false });
  const {
    capabilities,
  } = useInstanceAuthorization();
  const tabs = TABS.filter(({ to }) => {
    if (to === '/harness') return capabilities.can_chat;
    if (to === '/agents') return capabilities.can_use_agents;
    if (to === '/skills') return capabilities.can_use_skills;
    if (to === '/vaults') return capabilities.can_use_vault_secrets;
    return false;
  });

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
      {tabs.map(({ to, icon: Icon, key }) => {
        const active = pathname.startsWith(to);
        return (
          <NavLink
            key={to}
            ref={active ? activeTabRef : undefined}
            to={to}
            className={clsx(
              'flex shrink-0 items-center gap-1.5 rounded-full border px-3.5 py-1.5 text-[12.5px] font-medium transition',
              active ? 'border-transparent selected-glass font-semibold text-foreground' : 'border-edge text-muted bg-field',
            )}
          >
            <Icon className={clsx('size-3.5', active && 'text-mint-ink')} />
            <span>{t(key)}</span>
          </NavLink>
        );
      })}
    </div>
  );
};
