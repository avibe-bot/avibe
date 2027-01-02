import { useEffect, useState } from 'react';
import { CloudOff } from 'lucide-react';
import { useTranslation } from 'react-i18next';
import { probeServiceReadiness } from '../../lib/useServiceReadiness';
import { StatusDot } from '../SidebarStatusRow';

// What a chat shows when the server cannot be reached and it is reading what
// this device saved (docs/plans/local-sync-store.md, decision D4: one quiet
// connection notice and a marker where saved history ends; no per-conversation
// badge). While the service is updating its database, the same quiet slot shows
// the shared database-migrating sentence with a neutral starting indicator.

/** The chat's notice while it shows saved history because the server could not
 *  be reached, or while the database is updating during startup. */
export function ChatOfflineNotice({ migrating = false }: { migrating?: boolean }) {
  const { t } = useTranslation();
  if (migrating) {
    return (
      <div
        role="status"
        data-database-migrating=""
        className="mx-auto flex w-full max-w-[1080px] items-center gap-2 rounded-md border border-edge bg-surface-2 px-3 py-2 text-[12px] text-foreground shadow-elevation-0"
      >
        <StatusDot tone="connecting" />
        <span>{t('common.databaseMigrating')}</span>
      </div>
    );
  }
  return (
    <div
      role="status"
      className="mx-auto flex w-full max-w-[1080px] items-center gap-2 rounded-md border border-edge bg-surface-2 px-3 py-2 text-[12px] text-muted shadow-elevation-0"
    >
      <CloudOff aria-hidden className="size-3.5 shrink-0" />
      {t('chat.offline.notice')}
    </div>
  );
}

/** How long the live connection of an open chat may be away before the chat says so (Product). */
const AWAY_MS = 10_000;
/** A weak net can leave a question hanging: no answer by then is the answer. */
const ANSWER_MS = 5_000;

/** The same notice over the top edge of a chat that was open when the connection went: laid over it, so that nothing
 *  moves under his eyes. Only once Avibe does not answer either, or only its page server does, for one that starts or has stopped: a stream that a proxy
 *  cuts is no reason to say it. A page that comes back from the background begins to count again. */
export function ChatAwayNotice({ connected }: { connected: boolean }) {
  const [away, setAway] = useState(false);
  useEffect(() => {
    if (connected) return undefined;
    let asked = 0;
    let timer: number | undefined;
    const later = () => { timer = window.setTimeout(() => void ask(), AWAY_MS); };
    const ask = async () => {
      const mine = ++asked;
      const stop = new AbortController();
      const unanswered = window.setTimeout(() => stop.abort(), ANSWER_MS);
      const state = await probeServiceReadiness({ signal: stop.signal }).then((found) => found.state, () => 'unreachable' as const);
      window.clearTimeout(unanswered);
      if (mine !== asked) return;
      setAway(state === 'unreachable' || state === 'restarting' || state === 'stopped');
      later();
    };
    const begin = () => {
      asked += 1;
      window.clearTimeout(timer);
      setAway(false);
      if (document.visibilityState === 'visible') later();
    };
    begin();
    document.addEventListener('visibilitychange', begin);
    return () => {
      asked += 1;
      window.clearTimeout(timer);
      document.removeEventListener('visibilitychange', begin);
      setAway(false);
    };
  }, [connected]);
  if (connected || !away) return null;
  return (
    <div className="relative z-10 h-0 shrink-0">
      <div className="pointer-events-none absolute inset-x-0 top-0 px-3 pt-3 md:px-8">
        <ChatOfflineNotice />
      </div>
    </div>
  );
}

/** Where saved history ends and the server could not be reached for more: in
 *  the head slot of the transcript, in its fixed height, so nothing moves.
 *  Choosing it tries the server again. */
export function HistoryGapMarker({ onRetry }: { onRetry: () => void }) {
  const { t } = useTranslation();
  return (
    <button
      type="button"
      onClick={onRetry}
      className="flex h-8 items-center justify-center gap-1.5 text-[12px] text-muted hover:text-foreground"
    >
      <CloudOff aria-hidden className="size-3.5" />
      {t('chat.offline.historyGap')}
    </button>
  );
}
