import React from 'react';
import { Link, useInRouterContext } from 'react-router-dom';
import { useTranslation } from 'react-i18next';

import { KeptTail } from './ui/kept-tail';

export const DEVICE_STORAGE_WAITING_KEY = 'device.storageWaiting';
export const SERVICE_RUNTIME_ANCHOR = 'service-runtime';
export const SERVICE_RUNTIME_RESTART_PATH = `/settings/service#${SERVICE_RUNTIME_ANCHOR}`;

const RESTART_LINK_RE = /^([\s\S]*?)<restart>([\s\S]+?)<\/restart>([\s\S]*)$/;

export function parseRestartLinkTemplate(
  template: string,
): { before: string; label: string; after: string } | null {
  const match = RESTART_LINK_RE.exec(template);
  if (!match) return null;
  const [, before, label, after] = match;
  // Reject stray or nested tags so a malformed translation never leaks raw markup.
  if (before.includes('<') || label.includes('<') || after.includes('<')) return null;
  return { before, label, after };
}

type RestartAvibeSentenceProps = {
  /** Plain fallback sentence shown when linking is not authorized, not applicable, or the template is unavailable. */
  fallback: string;
  /** True only when the sentence represents `device.storageWaiting` and the viewer is the instance owner. */
  linkable: boolean;
  /** Apply `KeptTail` orphan prevention to the trailing text. */
  keepTail?: boolean;
};

export const RestartAvibeSentence: React.FC<RestartAvibeSentenceProps> = ({
  fallback,
  linkable,
  keepTail = false,
}) => {
  const { t, i18n } = useTranslation();
  const inRouter = useInRouterContext();

  if (!linkable || !inRouter) {
    return keepTail ? <KeptTail text={fallback} /> : <>{fallback}</>;
  }

  const rawLang = (i18n?.language ?? i18n?.resolvedLanguage ?? '').trim();
  const baseLang = rawLang.split('-')[0].toLowerCase();
  const rawTemplate = typeof i18n?.getResource === 'function'
    ? (rawLang ? i18n.getResource(rawLang, 'translation', 'errors.restart_to_link_phone_linked') : undefined)
      ?? (baseLang && baseLang !== rawLang
        ? i18n.getResource(baseLang, 'translation', 'errors.restart_to_link_phone_linked')
        : undefined)
    : t('errors.restart_to_link_phone_linked', { defaultValue: '' });
  const parts = typeof rawTemplate === 'string' ? parseRestartLinkTemplate(rawTemplate) : null;

  if (!parts) {
    return keepTail ? <KeptTail text={fallback} /> : <>{fallback}</>;
  }

  return (
    <>
      {parts.before}
      <Link
        to={SERVICE_RUNTIME_RESTART_PATH}
        className="rounded-[2px] underline decoration-current/50 underline-offset-2 transition-colors hover:decoration-current focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-offset-1"
      >
        {parts.label}
      </Link>
      {keepTail && parts.after ? <KeptTail text={parts.after} /> : parts.after}
    </>
  );
};
