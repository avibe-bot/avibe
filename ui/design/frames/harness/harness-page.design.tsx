// The Harness runs ledger, with a run's detail beside the list.
// Scheduled Tasks and Watches moved to WaitsPage (`abilities/waits.design.tsx`).
import { HarnessPage } from '@/components/workbench/HarnessPage';

import { frames } from '../../frame';
import { consolePage, phoneShell, workbenchFixtures } from '../workbench/fixtures';
import { harnessApi } from './fixtures';

const page = <HarnessPage />;
const none = { tasks: [], watches: [], runs: [] };

const designFrames = frames([
  {
    name: 'run-detail',
    title: 'Harness · 运行记录与运行详情',
    width: 1192,
    height: 900,
    status: 'shipped',
    route: '/harness?tab=runs&run=run_x8m2q4p7',
    fixtures: workbenchFixtures(harnessApi('runs')),
    render: consolePage(page),
  },
  {
    name: 'empty',
    title: 'Harness · 还没有运行记录',
    width: 1192,
    height: 700,
    status: 'shipped',
    route: '/harness?tab=runs',
    fixtures: workbenchFixtures(harnessApi('runs', none)),
    render: consolePage(page),
  },
  {
    name: 'phone',
    title: 'Harness · 手机',
    width: 390,
    height: 844,
    status: 'shipped',
    route: '/harness?tab=runs',
    fixtures: workbenchFixtures(harnessApi('runs')),
    render: phoneShell('/harness', page),
  },
]);

export default designFrames;
