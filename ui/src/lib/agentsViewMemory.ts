// Agents sub-tab parameter mapping (`?tab=definitions` for Agent 模板 and
// `?tab=running` for 运行中). A bare `/agents` always opens 智能 (Intelligence):
// the old remembered-tab storage (`avibe.agents.tab.v1`) no longer decides what
// bare navigation opens.

export type AgentsTabKey = 'definitions' | 'running';

export const AGENTS_TAB_ORDER: AgentsTabKey[] = ['definitions', 'running'];
export const DEFAULT_AGENTS_TAB: AgentsTabKey = 'definitions';

type ViewStorage = Pick<Storage, 'getItem' | 'setItem'>;

/**
 * Legacy helper retained for callers that ask for the default Agents sub-tab.
 * Remembered storage no longer overrides bare `/agents` navigation.
 */
export function readAgentsTab(_storage?: ViewStorage): AgentsTabKey {
  return DEFAULT_AGENTS_TAB;
}

/**
 * Reads an explicit `?tab=` sub-tab destination (`definitions` or `running`).
 * Returns `null` for an absent or unknown value so bare `/agents` opens 智能.
 */
export function agentsTabFromParam(param: string | null | undefined): AgentsTabKey | null {
  return (AGENTS_TAB_ORDER as string[]).includes(param ?? '') ? (param as AgentsTabKey) : null;
}

/**
 * Resolves the active sub-tab inside `AgentsPage`: an explicit `?tab=` wins;
 * otherwise defaults to `definitions` without consulting remembered tab memory.
 */
export function resolveAgentsTab(param: string | null | undefined, _storage?: ViewStorage): AgentsTabKey {
  return agentsTabFromParam(param) ?? DEFAULT_AGENTS_TAB;
}

/** No-op: bare `/agents` always opens 智能; tab clicks no longer persist tab memory. */
export function writeAgentsTab(_tab: AgentsTabKey, _storage?: ViewStorage): void {}
