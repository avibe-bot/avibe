// One wait on a partner's card (「在等什么」): the row of 定时和等待, without whose it is, since the
// card already says so. It opens that Task or Watch.
// ui/design: abilities/contacts/partner-card
import { useTranslation } from 'react-i18next';
import { useNavigate } from 'react-router-dom';

import type { BotCardWait } from '@/lib/apiClient/types';
import { useVisibleNow } from '@/lib/useVisibleNow';

import { formatWaitRow, waitKindLabel } from './waitsModel';
import { WaitRowItem } from './WaitsPrimitives';

const NO_BOTS = new Map<string, never>();

export function CardWaitRow({ wait }: { wait: BotCardWait }) {
  const { t } = useTranslation();
  const navigate = useNavigate();
  const now = useVisibleNow(30_000);
  const row = formatWaitRow({
    ...wait,
    owner: wait.owner ?? { session_id: null, title: null, handle: null, deleted: false },
    consecutive_failures: wait.consecutive_failures ?? 0,
  }, { group: 'waiting', botsByHandle: NO_BOTS, mainDefaultName: '', t, now });
  return (
    <WaitRowItem
      row={{ ...row, subtitle: row.whenText }}
      kindLabel={waitKindLabel(row.kind, t)}
      onSelect={(kind, id) => { void navigate(`/harness?${kind}=${encodeURIComponent(id)}`); }}
    />
  );
}
