// Mounts the shipped Desktop bootstrap DOM and stylesheet (`ui/src/desktop/bootstrapDom.ts` +
// `ui/src/desktop/bootstrap.css`) for design frames (`desktop/bootstrap.design.tsx`).
import { useEffect, useRef } from 'react';
import { useTranslation } from 'react-i18next';

import logoImg from '@/assets/logo.png';
import '@/desktop/bootstrap.css';
import { applyBootstrapCardView, mountBootstrapCard } from '@/desktop/bootstrapDom';
import {
  projectBootstrapCard,
  type BootstrapCatalog,
  type BootstrapStatus,
} from '@/desktop/bootstrapView';
import enJson from '@/i18n/en.json';
import zhJson from '@/i18n/zh.json';

const CATALOGS: Record<'en' | 'zh', BootstrapCatalog> = {
  en: enJson.desktopBootstrap as BootstrapCatalog,
  zh: zhJson.desktopBootstrap as BootstrapCatalog,
};

export function BootstrapWindow({
  status,
  slow = false,
}: {
  status: BootstrapStatus | null;
  slow?: boolean;
}) {
  const { i18n } = useTranslation();
  const hostRef = useRef<HTMLDivElement | null>(null);
  const locale = i18n.language.toLowerCase().startsWith('en') ? 'en' : 'zh';
  const catalog = CATALOGS[locale];
  const view = projectBootstrapCard(status, catalog, { slow });

  useEffect(() => {
    const host = hostRef.current;
    if (!host) return;
    const card = mountBootstrapCard(host, logoImg);
    applyBootstrapCardView(card, view, catalog);
  }, [catalog, view]);

  return <div ref={hostRef} className="size-full" />;
}
