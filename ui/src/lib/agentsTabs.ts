// The two views `/agents?tab=` opens beside 智能: `definitions` (Agent 模板) and `running` (运行中).
// The address alone decides; what a browser remembered of an older version (`avibe.agents.tab.v1`)
// is not read any more.

export type AgentsTabKey = 'definitions' | 'running';

export const AGENTS_TAB_ORDER: AgentsTabKey[] = ['definitions', 'running'];

/** `null` for an absent or unknown value: `/agents` alone is 智能. */
export function agentsTabFromParam(param: string | null | undefined): AgentsTabKey | null {
  return (AGENTS_TAB_ORDER as string[]).includes(param ?? '') ? (param as AgentsTabKey) : null;
}
