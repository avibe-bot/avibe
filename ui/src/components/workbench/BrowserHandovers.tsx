import { useEffect, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { useToast } from '../../context/ToastContext';
import { apiFetch } from '../../lib/apiFetch';
import { Button } from '../ui/button';

type Handover = { hold_id: string; online: boolean; waiting_for_user: boolean };

export function BrowserHandovers({ sessionId, active }: { sessionId: string; active: boolean }) {
  const { t } = useTranslation();
  const { showToast } = useToast();
  const [handovers, setHandovers] = useState<Handover[]>([]);
  const [pending, setPending] = useState<string>();
  const [revision, setRevision] = useState(0);
  const endpoint = `/api/sessions/${encodeURIComponent(sessionId)}/browser-handovers`;
  const observedEndpoint = useRef<string | null>(null);

  useEffect(() => {
    if (!active) return;
    const controller = new AbortController();
    let timer: ReturnType<typeof setTimeout>;
    async function load() {
      try {
        const response = await apiFetch(endpoint, { cache: 'no-store', signal: controller.signal });
        if (response.status === 403 || response.status === 404) {
          if (!controller.signal.aborted) setHandovers([]);
          // A session with a known projection can receive a new handover
          // after access is reopened. Do not poll an unavailable feature on
          // a fresh page, or retry an explicit authorization denial.
          if (response.status === 403 || observedEndpoint.current !== endpoint) return;
        }
        if (response.status === 503
            && (await response.json().catch(() => null))?.code === 'browser_access_disabled') {
          if (!controller.signal.aborted) setHandovers([]);
        }
        if (response.ok) {
          const data = await response.json() as { handovers?: Handover[] } | null;
          if (!Array.isArray(data?.handovers)) return;
          if (!controller.signal.aborted) {
            observedEndpoint.current = endpoint;
            setHandovers(data.handovers);
          }
        }
      } catch {
        // Keep Take back visible through a transient instance connection loss.
      }
      if (!controller.signal.aborted) timer = setTimeout(load, 5_000);
    }
    void load();
    return () => {
      controller.abort();
      clearTimeout(timer);
    };
  }, [active, endpoint, revision]);

  async function takeBack(holdId: string) {
    setPending(holdId);
    try {
      const response = await apiFetch(`${endpoint}/${encodeURIComponent(holdId)}/take-back`, { method: 'POST' });
      if (!response.ok) throw new Error('take_back_failed');
      setHandovers((rows) => rows.filter((row) => row.hold_id !== holdId));
    } catch {
      showToast(t('chat.browserHandover.takeBackFailed'), 'error');
    } finally {
      setPending(undefined);
      setRevision((value) => value + 1);
    }
  }

  return handovers.map((hold) => (
    <div key={hold.hold_id} className="flex items-center justify-between gap-3 border-t px-4 py-2 text-sm">
      <div>
        {t(hold.online ? 'chat.browserHandover.online' : 'chat.browserHandover.offline')}
        {hold.waiting_for_user && <div className="text-muted-foreground">{t('chat.browserHandover.waiting')}</div>}
      </div>
      <Button size="sm" variant="outline" disabled={pending !== undefined} onClick={() => void takeBack(hold.hold_id)}>
        {t('chat.browserHandover.takeBack')}
      </Button>
    </div>
  ));
}
