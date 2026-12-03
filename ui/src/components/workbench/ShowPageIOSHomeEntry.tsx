import { Plus } from 'lucide-react';
import { useTranslation } from 'react-i18next';

import type { ShowPageAccess } from '../../lib/showPageAccess';
import type { ShowPagePayload } from '../../lib/showPageLinks';
import { ShowPageSystemEntryGuide } from './ShowPageSystemEntryGuide';

/** Display-side selection only. The shell rereads access and the URL from its trusted instance. */
function showHomeScreenHref(page: ShowPagePayload, access: ShowPageAccess | null): string | null {
  if (page.offline || page.url_available === false || !['private', 'limited', 'public'].includes(page.visibility)) return null;
  const author = access?.can_manage === true || page.visibility === 'private';
  const href = author ? page.public_url || page.active_url || window.location.origin : page.public_url;
  if (!href || (!author && !page.share_id)) return null;
  try {
    const target = new URL(href, window.location.origin);
    if (target.protocol !== 'https:' || target.username || target.password || target.search || target.hash) return null;
    const route = author ? `/show/${encodeURIComponent(page.session_id)}/` : `/p/${encodeURIComponent(page.share_id!)}/`;
    if (!author && target.pathname !== route) return null;
    target.pathname = route;
    return target.href;
  } catch {
    return null;
  }
}

// ui/design: show-pages/ios-sharing/home
export function ShowPageIOSHomeEntry({ payload, access }: {
  payload: ShowPagePayload;
  access: ShowPageAccess | null;
}) {
  const { t } = useTranslation();
  const link = showHomeScreenHref(payload, access);
  if (!link) return <ShowPageSystemEntryGuide mode="unavailable" />;

  return (
    <div className="pt-2">
      <div className="flex items-center gap-1.5 text-xs font-medium text-foreground">
        <Plus className="size-3.5 shrink-0 text-cyan-ink" />
        {t('chat.showPage.addToHomeTitle')}
      </div>
      <p className="mt-2 text-xs leading-relaxed text-muted">{t('chat.showPage.addToHomeBodyInApp')}</p>
    </div>
  );
}
