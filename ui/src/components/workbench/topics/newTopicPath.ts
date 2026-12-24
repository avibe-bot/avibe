/** The address of a topic not yet begun: with whom, and the Project whose ＋ was pressed. */
export function newTopicPath({ partner, projectId }: { partner: string | null; projectId: string | null }): string {
  const params = new URLSearchParams();
  if (partner) params.set('with', partner);
  if (projectId) params.set('project', projectId);
  const query = params.toString();
  return query ? `/topics/new?${query}` : '/topics/new';
}

export function readNewTopicAddress(params: URLSearchParams): { partner: string | null; projectId: string | null } {
  return { partner: params.get('with')?.trim() || null, projectId: params.get('project')?.trim() || null };
}
