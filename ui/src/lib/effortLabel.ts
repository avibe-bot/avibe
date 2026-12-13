import type { TFunction } from 'i18next';

/**
 * Translate a reasoning-effort token through the shared `chat.picker.effortOptions`
 * catalog, falling back to the raw token for custom or unknown values.
 */
export function effortLabel(t: TFunction, effort: string): string {
  return t(`chat.picker.effortOptions.${effort}`, { defaultValue: effort });
}
