import React from 'react';
import { Link, useInRouterContext } from 'react-router-dom';
import { useTranslation } from 'react-i18next';

import {
  SERVICE_RUNTIME_RESTART_PATH,
  parseRestartLinkTemplate,
} from '@/lib/restartAvibeSentence';
import { KeptTail } from './ui/kept-tail';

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
