// One balance on a page of its own (ui/design: models/balance), opened from a row of 智能.
import * as React from 'react';
import { ChevronLeft } from 'lucide-react';
import { useTranslation } from 'react-i18next';
import { useLocation, useNavigate, useParams } from 'react-router-dom';

import { Button } from '@/components/ui/button';
import { settingsOverlayContinuationState } from '@/lib/settingsOverlay';
import { DirectBalance, NoBalance, RelayBalance } from './Balance';
import { MODEL_HUB_USAGE_PATH, modelHubSourcePath } from './modelHubRoutes';
import { modelsApi } from './modelsApi';
import type { Source } from './types';
import { useBalance } from './useBalance';

const readMonth = () => modelsApi.getUsageSummary('30d');
const NO_SOURCES: Source[] = [];

export const BalancePage: React.FC = () => {
  const { id = '' } = useParams();
  return <Balance key={id} id={id} />;
};

const Balance: React.FC<{ id: string }> = ({ id }) => {
  const { t } = useTranslation();
  const navigate = useNavigate();
  const location = useLocation();
  const balance = useBalance(true, id);
  const [sources, setSources] = React.useState<Source[] | null>(null);
  const headingRef = React.useRef<HTMLHeadingElement>(null);
  React.useEffect(() => {
    let current = true;
    // Without the Sources the page still stands; only the names of their models are missing.
    modelsApi.listSources().then((list) => { if (current) setSources(list); }).catch(() => { if (current) setSources(NO_SOURCES); });
    return () => { current = false; };
  }, []);

  const account = balance.summary?.accounts.find((item) => item.id === id) ?? null;
  const silent = balance.summary?.unsupported.includes(id) ? sources?.find((source) => source.id === id) ?? null : null;
  const shown = account !== null || silent !== null;
  React.useEffect(() => { if (shown) headingRef.current?.focus(); }, [shown]);
  // Only a read made for this address can say that it names nothing.
  const nothing = !shown && sources !== null && balance.answered === id && !balance.summary?.pending?.includes(id);

  const open = (to: string) => { void navigate(to, { state: settingsOverlayContinuationState(location) }); };
  const back = () => {
    const index = (window.history.state as { idx?: number } | null)?.idx;
    void (typeof index === 'number' && index > 0 ? navigate(-1) : navigate('/agents'));
  };
  return (
    <div className="mx-auto flex w-full max-w-2xl flex-col gap-2 pb-2">
      <div className="flex h-8 items-center">
        <button type="button" onClick={back} aria-label={t('common.back')} className="-ml-1 grid size-8 place-items-center rounded-lg text-muted transition-colors hover:bg-wash hover:text-foreground">
          <ChevronLeft className="size-4.5" />
        </button>
      </div>
      {account !== null && (account.kind === 'relay'
        ? <RelayBalance account={account} balance={balance} sources={sources ?? NO_SOURCES} onOpenSource={(sourceId) => open(modelHubSourcePath(sourceId))} headingRef={headingRef} />
        : <DirectBalance account={account} balance={balance} readMonth={readMonth} onOpenUsage={() => open(MODEL_HUB_USAGE_PATH)} headingRef={headingRef} />)}
      {silent !== null && <NoBalance source={silent} readMonth={readMonth} headingRef={headingRef} />}
      {nothing && (
        <div className="flex items-center justify-between gap-3 text-sm">
          <p className="text-muted" role="status">{t('models.balance.error.unavailable')}</p>
          <Button variant="secondary" size="xs" className="shrink-0" disabled={balance.refreshing} onClick={() => void balance.refresh()}>{t('settings.models.balance.asked.again')}</Button>
        </div>
      )}
    </div>
  );
};
