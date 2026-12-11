import { preloadableLazy } from '../../lib/preloadableLazy';

export const LazyAgentRoutePickerMenu = preloadableLazy(() =>
  import('./AgentRoutePickerMenu').then((module) => module.AgentRoutePickerMenu),
);
