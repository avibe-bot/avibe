/**
 * React presentation wrapper around the shipped Desktop bootstrap DOM and
 * stylesheet (`bootstrapDom.ts` + `bootstrap.css`). Used by the shipped
 * `desktop/bootstrap` design frames so frames pass only fixture props and hold
 * no mounting or state logic.
 * ui/design: desktop/bootstrap/*
 */
import { useLayoutEffect, useRef } from 'react';
import { useTranslation } from 'react-i18next';

import logoImg from '@/assets/logo.png';
import enJson from '@/i18n/en.json';
import zhJson from '@/i18n/zh.json';
import { SUPPORT_EMAIL } from '@/lib/support';

import './bootstrap.css';
import { applyBootstrapCardView, mountBootstrapCard, type BootstrapCardElements } from './bootstrapDom';
import {
  projectBootstrapCard,
  type BootstrapCatalog,
  type BootstrapPlatform,
  type BootstrapStatus,
} from './bootstrapView';

const CATALOGS: Record<'en' | 'zh', BootstrapCatalog> = {
  en: enJson.desktopBootstrap as BootstrapCatalog,
  zh: zhJson.desktopBootstrap as BootstrapCatalog,
};

export interface BootstrapCardViewProps {
  status: BootstrapStatus | null;
  slow?: boolean;
  unavailable?: boolean;
  platform?: BootstrapPlatform;
}

export function BootstrapCardView({
  status,
  slow = false,
  unavailable = false,
  platform,
}: BootstrapCardViewProps) {
  const { i18n } = useTranslation();
  const hostRef = useRef<HTMLDivElement | null>(null);
  const cardRef = useRef<BootstrapCardElements | null>(null);
  const locale = i18n.language.toLowerCase().startsWith('en') ? 'en' : 'zh';
  const catalog = CATALOGS[locale];

  useLayoutEffect(() => {
    const host = hostRef.current;
    if (!host) return;
    cardRef.current = mountBootstrapCard(host, logoImg);
    return () => {
      cardRef.current = null;
      host.replaceChildren();
    };
  }, []);

  useLayoutEffect(() => {
    const card = cardRef.current;
    if (!card) return;
    applyBootstrapCardView(
      card,
      projectBootstrapCard(status, catalog, { slow, unavailable, supportEmail: SUPPORT_EMAIL, platform }),
      catalog,
    );
  }, [catalog, platform, slow, status, unavailable]);

  return <div ref={hostRef} className="size-full" />;
}
