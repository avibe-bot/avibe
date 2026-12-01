import { useState } from 'react';
import { Plus } from 'lucide-react';
import { useTranslation } from 'react-i18next';

import { Button } from '../ui/button';
import { useToast } from '../../context/ToastContext';
import { openNativeShowInSafari } from '../../lib/native';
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
export function ShowPageIOSHomeEntry({ payload, access, onOpenBrowser, onCopyLink }: {
  payload: ShowPagePayload;
  access: ShowPageAccess | null;
  onOpenBrowser: () => void;
  onCopyLink: () => void;
}) {
  const { t } = useTranslation();
  const { showToast } = useToast();
  const [busy, setBusy] = useState(false);
  const [failed, setFailed] = useState(false);
  const link = showHomeScreenHref(payload, access);
  if (!link) return <ShowPageSystemEntryGuide mode="unavailable" />;
  if (failed) return <ShowPageSystemEntryGuide mode="native" onOpenBrowser={onOpenBrowser} onCopyLink={onCopyLink} />;

  const open = async () => {
    if (busy) return;
    setBusy(true);
    const opened = await openNativeShowInSafari(payload.session_id, link);
    setBusy(false);
    if (!opened) {
      setFailed(true);
      showToast(t('chat.showPage.homeScreenOpenFailed'), 'error');
    }
  };
  return (
    <div className="pt-2">
      <div className="space-y-2">
        <Button type="button" variant="outline" size="sm" className="h-7 shrink-0 px-2.5" disabled={busy} onClick={() => { void open(); }}>
          <Plus className="mr-1.5 size-3.5" />
          {t('chat.showPage.addToHomeTitle')}
        </Button>
        <p className="text-xs leading-relaxed text-muted">{t('chat.showPage.addToHomeBodyInApp')}</p>
      </div>
    </div>
  );
}
