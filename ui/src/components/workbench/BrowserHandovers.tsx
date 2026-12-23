import { useEffect, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { useToast } from '../../context/ToastContext';
import { apiFetch } from '../../lib/apiFetch';
import { Button } from '../ui/button';

type Handover = { hold_id: string; online: boolean; waiting_for_user: boolean };

// Remember a server-wide 404 (feature disabled, e.g. SHIPS_BROWSER_ACCOUNT_CHANNEL = False)
// for the lifetime of this page so subsequent session switches issue zero wasted 404s.
let browserHandoversDisabled = false;

function handoversEqual(prev: Handover[], next: Handover[]): boolean {
  if (prev.length !== next.length) return false;
  for (let i = 0; i < prev.length; i += 1) {
    if (
      prev[i].hold_id !== next[i].hold_id
      || prev[i].online !== next[i].online
      || prev[i].waiting_for_user !== next[i].waiting_for_user
    ) {
      return false;
    }
  }
  return true;
}

export function BrowserHandovers({ sessionId, active }: { sessionId: string; active: boolean }) {
  const { t } = useTranslation();
  const { showToast } = useToast();
  const [handovers, setHandovers] = useState<Handover[]>([]);
  const [pending, setPending] = useState<string>();
  const [revision, setRevision] = useState(0);
  const endpoint = `/api/sessions/${encodeURIComponent(sessionId)}/browser-handovers`;

  useEffect(() => {
    if (!active || browserHandoversDisabled) return;
    let controller: AbortController | null = null;
    let timer: ReturnType<typeof setTimeout> | undefined;
    let stopped = false;

    const scheduleNext = () => {
      clearTimeout(timer);
      if (stopped || browserHandoversDisabled || document.visibilityState !== 'visible') return;
      timer = setTimeout(() => {
        void load();
      }, 5_000);
    };

    async function load() {
      if (stopped || browserHandoversDisabled || document.visibilityState !== 'visible') return;
      clearTimeout(timer);
      controller?.abort();
      const requestController = new AbortController();
      controller = requestController;
      try {
        const response = await apiFetch(endpoint, { cache: 'no-store', signal: requestController.signal });
        if (requestController.signal.aborted || stopped) return;
        if (response.status === 404) {
          browserHandoversDisabled = true;
          stopped = true;
          setHandovers((prev) => (prev.length === 0 ? prev : []));
          return;
        }
        if (response.status === 403) {
          stopped = true;
          setHandovers((prev) => (prev.length === 0 ? prev : []));
          return;
        }
        if (response.ok) {
          const data = await response.json() as { handovers?: Handover[] } | null;
          if (requestController.signal.aborted || stopped) return;
          if (!Array.isArray(data?.handovers)) return;
          const next = data.handovers;
          setHandovers((prev) => (handoversEqual(prev, next) ? prev : next));
        }
      } catch {
        // Keep Take back visible through a transient instance connection loss.
      }
      if (!requestController.signal.aborted && !stopped) scheduleNext();
    }

    const handleVisibilityChange = () => {
      if (stopped || browserHandoversDisabled) return;
      if (document.visibilityState === 'visible') {
        void load();
      } else {
        clearTimeout(timer);
        controller?.abort();
        controller = null;
      }
    };

    document.addEventListener('visibilitychange', handleVisibilityChange);
    if (document.visibilityState === 'visible') {
      void load();
    }
    return () => {
      stopped = true;
      clearTimeout(timer);
      controller?.abort();
      document.removeEventListener('visibilitychange', handleVisibilityChange);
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
