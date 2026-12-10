// Display-only projection helpers for explicitly declared model families.
//
// Architectural boundary:
// - Every row's literal `id` is the ONLY action value (save, route, probe,
//   test, edit, remove, refusal clear, Agent/Session pick).
// - Optional `family_id`, `family_efforts`, `family_default`, and `selectable`
//   are server-derived read-only display/collapse metadata. They are never
//   inferred from spelling or display names and never written back on PUT.
import type { BackendModel, SuppliedModel } from './types';

export type FamilyDisplayFields = {
  family_id?: string | null;
  family_efforts?: string[];
  family_default?: boolean;
  selectable?: 'no';
};

/** Exact code-point comparison for deterministic tie-breaking (never locale or engine order). */
export const compareCodePoint = (left: string, right: string): number => (
  left < right ? -1 : left > right ? 1 : 0
);

/** Non-empty server-declared family ID, or null when absent. */
export const readFamilyId = (row: { family_id?: unknown }): string | null => (
  typeof row.family_id === 'string' && row.family_id.length > 0 ? row.family_id : null
);

/** Server-declared effort ladder for a family row; empty when absent. */
export const readFamilyEfforts = (row: { family_efforts?: unknown }): string[] => {
  if (!Array.isArray(row.family_efforts)) return [];
  return [...new Set(
    row.family_efforts.filter((effort): effort is string => typeof effort === 'string' && effort.length > 0),
  )];
};

/** True when a declared row is excluded from automatic offers (`selectable: 'no'`). */
export const isNonSelectableMember = (row: { selectable?: unknown }): boolean => row.selectable === 'no';

/** Count rows sharing each non-empty `family_id` within one rendered list/group. */
export const countByFamilyId = (rows: readonly { family_id?: string | null }[]): Map<string, number> => {
  const counts = new Map<string, number>();
  for (const row of rows) {
    const familyId = readFamilyId(row);
    if (!familyId) continue;
    counts.set(familyId, (counts.get(familyId) ?? 0) + 1);
  }
  return counts;
};

export type FamilyRowPresentation = {
  /** Primary display name when distinct from `secondaryId`, or null when the ID itself is the primary line. */
  displayName: string | null;
  /** Plain `family_id` when single-member; exact registered `id` when multiple siblings are visible. */
  displayId: string;
  /** True when the row has multiple visible siblings and must show its exact registered `id` on line 2. */
  multiSibling: boolean;
  /** Non-empty plain family ID. */
  familyId: string;
};

/**
 * Display-only presentation for a row that carries an explicit `family_id`.
 * Returns null when `family_id` is absent so callers keep byte-for-byte master
 * rendering (including `#5251`'s `family_efforts`-only fixtures).
 *
 * Never fabricates a display name: uses existing `display_name` when present,
 * otherwise the declared `family_id`.
 */
export const familyRowPresentation = (
  row: { id: string; display_name?: string | null; family_id?: string | null },
  siblingCount: number,
): FamilyRowPresentation | null => {
  const familyId = readFamilyId(row);
  if (!familyId) return null;
  const multiSibling = siblingCount > 1;
  const displayId = multiSibling ? row.id : familyId;
  const existingName = typeof row.display_name === 'string' && row.display_name.length > 0
    ? row.display_name
    : null;
  // When multiple siblings share a nameless family, show `family_id` as line 1
  // and each member's exact `id` on line 2 so both remain visually distinguishable.
  const primary = existingName ?? (multiSibling && row.id !== familyId ? familyId : null);
  const displayName = primary && primary !== displayId ? primary : null;
  return { displayName, displayId, multiSibling, familyId };
};

export type CollapsedSourceModels = {
  /** Visible Source rows in stable display order. */
  models: SuppliedModel[];
  /** Exact member IDs that must show their literal `model.id` (e.g. multiple visible siblings or actionable non-selectable rows). */
  exactIdModelIds: ReadonlySet<string>;
};

/**
 * Collapse automatic offers on one Source while keeping every manual, saved, or
 * evidence-bearing member individually actionable with its exact `model.id`.
 *
 * - Absent declarations (no row carries `family_id` or `selectable: 'no'`):
 *   returns the input list verbatim (byte-for-byte master behavior).
 * - `selectable: 'no'` automatic discovered rows without evidence are hidden;
 *   if manual or carrying capability/refusal evidence (or protected), they stay
 *   visible with their exact `model.id`.
 * - Selectable rows sharing a `family_id` pick one representative:
 *   `family_default === true` (code-point tie-break if multiple), else ascending
 *   code-point `id` — never engine row order.
 * - Any non-representative sibling that is manual, protected, or holds evidence
 *   stays visible beside the representative, and all visible members of that
 *   family show their exact `model.id` on line 2.
 */
export const collapseSourceModels = (
  rawModels: readonly SuppliedModel[],
  hasEvidence: (model: SuppliedModel) => boolean,
  isProtected: (model: SuppliedModel) => boolean = () => false,
  savedModelIds: ReadonlySet<string> = new Set(),
): CollapsedSourceModels => {
  const hasMetadata = rawModels.some((model) => readFamilyId(model) !== null || isNonSelectableMember(model));
  if (!hasMetadata) {
    return { models: [...rawModels], exactIdModelIds: new Set() };
  }

  const actionable = (model: SuppliedModel): boolean => (
    model.origin === 'manual'
    || savedModelIds.has(model.id)
    || hasEvidence(model)
    || isProtected(model)
  );

  // Group selectable declared-family rows on this single Source.
  const selectableFamilies = new Map<string, SuppliedModel[]>();
  for (const model of rawModels) {
    if (isNonSelectableMember(model)) continue;
    const familyId = readFamilyId(model);
    if (!familyId) continue;
    const members = selectableFamilies.get(familyId) ?? [];
    members.push(model);
    selectableFamilies.set(familyId, members);
  }

  // Pick one deterministic representative per selectable family:
  // eligible declared default first, else ascending code-point exact ID.
  // When one member is already saved/evidence-bearing, it represents the family
  // (a single saved member still shows as family); when multiple members are
  // saved/manual/evidence-bearing, all stay individually actionable with exact IDs.
  const singleRowByFamily = new Map<string, SuppliedModel>();
  const visibleMembersByFamily = new Map<string, Set<string>>();
  for (const [familyId, members] of selectableFamilies) {
    const sorted = [...members].sort((left, right) => {
      const leftDefault = left.family_default === true ? 0 : 1;
      const rightDefault = right.family_default === true ? 0 : 1;
      if (leftDefault !== rightDefault) return leftDefault - rightDefault;
      return compareCodePoint(left.id, right.id);
    });
    const representative = sorted[0];
    const special = members.filter(actionable);
    if (special.length === 0) {
      singleRowByFamily.set(familyId, representative);
      visibleMembersByFamily.set(familyId, new Set([representative.id]));
    } else if (special.length === 1) {
      singleRowByFamily.set(familyId, special[0]);
      visibleMembersByFamily.set(familyId, new Set([special[0].id]));
    } else {
      visibleMembersByFamily.set(familyId, new Set(special.map((member) => member.id)));
    }
  }

  const visible: SuppliedModel[] = [];
  const exactIdModelIds = new Set<string>();
  const emittedSingleFor = new Set<string>();

  for (const model of rawModels) {
    if (isNonSelectableMember(model)) {
      if (actionable(model)) {
        visible.push(model);
        exactIdModelIds.add(model.id);
      }
      continue;
    }

    const familyId = readFamilyId(model);
    if (!familyId) {
      visible.push(model);
      continue;
    }

    const keep = visibleMembersByFamily.get(familyId);
    if (!keep) {
      visible.push(model);
      continue;
    }

    const single = singleRowByFamily.get(familyId);
    if (single && keep.size === 1) {
      // Collapsed to a single family row, anchored at the family's first raw position
      // so listing reorder cannot jump the row around. Manual rows still display their
      // exact ID so Remove clearly names the manual entry.
      if (!emittedSingleFor.has(familyId)) {
        emittedSingleFor.add(familyId);
        visible.push(single);
        if (single.origin === 'manual') exactIdModelIds.add(single.id);
      }
      continue;
    }

    // Multiple actionable siblings visible: keep each member individually
    // actionable with its exact registered ID on line 2.
    if (keep.has(model.id)) {
      visible.push(model);
      exactIdModelIds.add(model.id);
    }
  }

  return { models: visible, exactIdModelIds };
};

/**
 * Strip all server-derived read-only display/runtime fields from a `BackendModel`
 * before sending it in `PUT /api/models/agents/<backend>/models`, so untouched
 * saves never echo display metadata into stored catalog rows.
 */
export const persistedBackendModel = (model: BackendModel): BackendModel => ({
  id: model.id,
  display_name: model.display_name,
  origin: model.origin,
  models_dev_id: model.models_dev_id,
  context_window: model.context_window,
  max_output_tokens: model.max_output_tokens,
  input_modalities: [...model.input_modalities],
  output_modalities: [...model.output_modalities],
  supports_tools: model.supports_tools,
  supports_reasoning: model.supports_reasoning,
  reasoning_efforts: [...model.reasoning_efforts],
  ...(model.native_protocol !== undefined ? { native_protocol: model.native_protocol } : {}),
  locked: model.locked,
  routeable: model.routeable,
});
