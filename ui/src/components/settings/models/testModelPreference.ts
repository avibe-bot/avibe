import type { SuppliedModel } from './types';

// Ordered preferences, not invented inventory. These exact IDs are already
// present in the bundled backend catalog; only upstream/manual rows may win.
// Keep tuning this small list separate from provider/model capability metadata.
export const PREFERRED_TEST_MODEL_IDS = [
  'gpt-5.6-luna',
  'claude-sonnet-5',
  'gpt-5.4-mini',
  'claude-sonnet-4-6',
] as const;

export const selectTestModel = (
  models: readonly SuppliedModel[],
  selected = '',
): string => {
  const active = models.filter((model) => !model.retired);
  const ids = active.map((model) => model.id);
  if (selected && ids.includes(selected)) return selected;
  const preferred = PREFERRED_TEST_MODEL_IDS.find((id) => ids.includes(id));
  if (preferred) return preferred;
  const selectable = active.filter((model) => model.selectable !== 'no');
  const familyDefault = selectable.find((model) => model.family_default === true);
  if (familyDefault) return familyDefault.id;
  return selectable[0]?.id ?? ids[0] ?? '';
};
