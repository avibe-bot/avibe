// Component-only scene wrappers for `docs/screens.design.tsx` (keeps react-refresh lint clean).
import { useTranslation } from 'react-i18next';

import { DesktopScreen } from '../../shell/DesktopScreen';
import { DESIGN_NOW } from '../../shell/clock';
import {
  formatOpenedWait,
  formatWaitRow,
  waitSelectionKey,
} from '@/components/workbench/waits/waitsModel';
import { WaitOpenView } from '@/components/workbench/waits/WaitOpenView';
import { WaitsPageView } from '@/components/workbench/waits/WaitsPageView';

import { IntelligenceScene } from '../abilities/IntelligenceScene';
import {
  DOCS_BALANCE,
  DOCS_MODEL_LABELS,
  DOCS_QUOTA,
  DOCS_SOURCES,
  DOCS_STATUSES,
  WAITS_COUNTS,
  docsBots,
  docsOpenedTask,
  docsOpenedWatch,
  docsRuns,
  docsWaitRows,
  securityAgentFull,
} from './fixtures';

const noop = () => {};

export function DocsIntelligenceScene({ withSelectedBot = false }: { withSelectedBot?: boolean }) {
  return (
    <DesktopScreen
      page={
        <IntelligenceScene
          wide={withSelectedBot}
          bots={docsBots}
          statuses={DOCS_STATUSES}
          sources={DOCS_SOURCES}
          quota={DOCS_QUOTA}
          balance={DOCS_BALANCE}
          running={4}
          templates={4}
          selectedHandle={withSelectedBot ? 'security' : null}
          selectedAgent={withSelectedBot ? securityAgentFull : null}
          modelLabels={DOCS_MODEL_LABELS}
          now={DESIGN_NOW}
        />
      }
    />
  );
}

export function DocsWaitsScene({ openKind }: { openKind: 'task' | 'watch' }) {
  const { t } = useTranslation();
  const botsByHandle = new Map(docsBots.map((b) => [b.handle, b]));
  const botsBySession = new Map(docsBots.map((b) => [b.session_id, b]));
  const mainDefaultName = t('bots.mainDefaultName', { defaultValue: 'Vibey' });
  const rows = docsWaitRows().map((row) =>
    formatWaitRow(row, { group: 'waiting', botsByHandle, mainDefaultName, t, now: DESIGN_NOW }),
  );
  const selectedId = openKind === 'task' ? 'task_monday_brief' : 'watch_preview_ci';
  const detailModel =
    openKind === 'task'
      ? formatOpenedWait(docsOpenedTask(), 'task', docsRuns('task'), {
          botsByHandle,
          botsBySessionId: botsBySession,
          mainDefaultName,
          t,
          now: DESIGN_NOW,
        })
      : formatOpenedWait(docsOpenedWatch(), 'watch', docsRuns('watch'), {
          botsByHandle,
          botsBySessionId: botsBySession,
          mainDefaultName,
          t,
          now: DESIGN_NOW,
        });

  return (
    <DesktopScreen
      page={
        <WaitsPageView
          rows={rows}
          counts={WAITS_COUNTS}
          group="waiting"
          onGroupChange={noop}
          search=""
          onSearchChange={noop}
          backTo="/contacts"
          hasMore={false}
          onLoadMore={noop}
          selectedKey={waitSelectionKey(openKind, selectedId)}
          onSelect={noop}
          detail={
            <WaitOpenView
              model={detailModel}
              onBack={noop}
              backMobileOnly
              onTogglePause={noop}
              onRunNow={noop}
              onDelete={noop}
              defaultMoreOpen
            />
          }
          onOpenCreate={noop}
          bannerEnabled
          canManageBanner
          onToggleBanner={noop}
        />
      }
    />
  );
}
