import { useSearchParams } from 'react-router-dom';

import { HarnessPage, WaitsPage } from '../../routePages';
import { isHarnessRunsRoute } from '../../lib/harnessRoutes';

/**
 * Route controller for `/harness`:
 * - `/harness`, `?tab=tasks`, `?tab=watches`, retired `?tab=` values,
 *   `?owner=`, `?session=`, `?task=`, `?watch=`, and `?definition=` open
 *   定时和等待 (`WaitsPage`).
 * - `?tab=runs` (and `?run=` without a wait selection) opens today's Runs
 *   ledger (`HarnessPage`).
 */
export function HarnessRoute() {
  const [searchParams] = useSearchParams();
  if (isHarnessRunsRoute(searchParams)) {
    return <HarnessPage />;
  }
  return <WaitsPage />;
}
