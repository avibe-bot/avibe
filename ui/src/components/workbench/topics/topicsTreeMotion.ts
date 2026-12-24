import { treeMotion } from '../treeMotion';

type DescribedGroup = {
  open: boolean;
  rows: readonly { id: string }[] | null;
  more: boolean;
};

/**
 * Motion plan for the one list (`FlipList`): root topics (when present) plus
 * every Project group through the shipped `treeMotion`. Order changes within
 * a group glide; opening, closing, or reordering a Project cuts.
 */
export function topicsTreeMotion(
  rootRows: readonly { id: string }[],
  rootMore: boolean,
  projects: readonly { id: string }[] | null,
  describeProject: (projectId: string) => DescribedGroup,
): { ids: string[]; group: string } {
  const base = treeMotion(projects, describeProject);
  const ids: string[] = [];
  const rootGroup = rootRows.length > 0 ? 'root:rows' : 'root:empty';
  for (const row of rootRows) ids.push(row.id);
  if (rootMore && rootRows.length > 0) ids.push('more:root');
  ids.push(...base.ids);
  return {
    ids,
    group: base.group ? `${rootGroup}|${base.group}` : rootGroup,
  };
}
