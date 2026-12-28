/**
 * True when `/harness?...` targets today's Runs ledger (`HarnessPage`) rather
 * than 定时和等待 (`WaitsPage`). Bare `/harness`, `?tab=tasks`, `?tab=watches`,
 * `?owner=`, `?session=`, `?task=`, `?watch=`, and `?definition=` all return
 * `false` so they open `WaitsPage`.
 */
export function isHarnessRunsRoute(params: URLSearchParams): boolean {
  const tab = params.get('tab');
  if (tab === 'runs') return true;
  if (tab !== null && tab !== '') return false;
  if (params.get('task') || params.get('watch') || params.get('definition')) return false;
  return Boolean(params.get('run'));
}
