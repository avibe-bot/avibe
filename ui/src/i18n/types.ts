import type { TranslationTextKey } from './i18next';

/** Text leaves that resolve without count. Native t also accepts plural families with count. */
export type TranslationKey = TranslationTextKey;

/** Finite suffixes/prefixes for consumers that intentionally compose a path. */
export type TranslationSuffix<Prefix extends string> =
  Extract<TranslationKey, `${Prefix}.${string}`> extends `${Prefix}.${infer Suffix}` ? Suffix : never;
export type TranslationPrefix<Suffix extends string> =
  Extract<TranslationKey, `${string}.${Suffix}`> extends `${infer Prefix}.${Suffix}` ? Prefix : never;
