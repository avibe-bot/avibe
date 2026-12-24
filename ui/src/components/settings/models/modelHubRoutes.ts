// Where a Model Hub route lands, by capability. Pure so the redirect contract can be
// asserted without mounting the router (see ModelHubCapabilityGate.test.tsx).

import { SETTINGS_LANDING_PATH } from '@/lib/adminNavigation';

export const MODEL_HUB_SETTINGS_PATH = '/settings/models';
export const MODEL_HUB_DISABLED_REDIRECT = '/settings/backends';

export const modelHubDisabledRedirect = (overSetup: boolean): string =>
  overSetup ? SETTINGS_LANDING_PATH : MODEL_HUB_DISABLED_REDIRECT;

export const modelHubRouteTarget = (
  requestedPath: string,
  enabled: boolean,
  overSetup = false,
): string => enabled ? requestedPath : modelHubDisabledRedirect(overSetup);

// Opens the Model Hub with one Source's detail in front, so a failed turn's
// 「Open Models」 lands on the Source that failed, where its key is replaced.
export const MODEL_HUB_SOURCE_PARAM = 'source';

export const modelHubSourcePath = (sourceId: string): string =>
  `${MODEL_HUB_SETTINGS_PATH}?${MODEL_HUB_SOURCE_PARAM}=${encodeURIComponent(sourceId)}`;

// One balance, on a page of its own: by the account id the balance read gives it, or by
// the id of a Source whose provider tells none.
export const modelHubBalancePath = (id: string): string => `/balance/${encodeURIComponent(id)}`;

// Opens 用量.
export const MODEL_HUB_USAGE_PATH = `${MODEL_HUB_SETTINGS_PATH}?tab=usage`;
// Opens 订阅额度, at one signed-in account when `account` names its Source.
export const MODEL_HUB_TAB_PARAM = 'tab';
export const MODEL_HUB_ACCOUNT_PARAM = 'account';
