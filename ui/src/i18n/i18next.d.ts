import type en from './en.json';
import type accountEn from './desktop/en.json';
import type { ResourcePaths, ResourceTextPaths, ResourceValue } from './resourceTypes';
import type { DefaultNamespace, Namespace, TOptions } from 'i18next';
import 'i18next';

type MergedResources = typeof en & typeof accountEn;
// Switch-on-only keys live in ./topicList/{en,zh}.json (kept out of this
// ambient file's import graph so desktop bootstrap builds stay untouched;
// translationContract.test.ts pins this union against TOPIC_LIST_ONLY_KEYS).
export type TopicListOnlyKey =
  | 'errors.not_in_list'
  | 'errors.move_project_archived'
  | 'errors.move_failed'
  | 'errors.move_refused'
  | 'topics.summary.image'
  | 'topics.summary.imageNamed';
export type TranslationTextKey =
  | ResourceTextPaths<typeof en>
  | ResourceTextPaths<typeof accountEn>
  | TopicListOnlyKey;
type AnyResourceKey = ResourcePaths<typeof en> | ResourcePaths<typeof accountEn>;
type PluralSuffix = 'zero' | 'one' | 'two' | 'few' | 'many' | 'other';
type PluralBase<K extends string> = K extends `${string}_${string}`
  ? K extends `${infer Base}_ordinal_${PluralSuffix}`
    ? Base
    : K extends `${infer Base}_${PluralSuffix}`
      ? Base
      : never
  : never;
type KnownTextKey = TranslationTextKey | PluralBase<TranslationTextKey>;

declare module 'i18next' {
  interface CustomTypeOptions {
    // Expose only flattened text leaves + plural bases so i18next's built-in
    // `KeysBuilderWithReturnObjects` (evaluated by `useTranslation()` via
    // `KeyPrefix<Ns>`) does not recursively expand ~600 container objects only
    // to discard them under `keySeparator: never`, and `WithOrWithoutPlural`
    // does not re-run 12 template checks across all ~7.8k keys in every checker.
    // Container/array lookups with `returnObjects: true` are typed by `TFunction` below.
    resources: { translation: Record<KnownTextKey, string> };
    // Paths and plural bases are already expanded in the TYPE representation.
    // The runtime retains its default '.' / '_' separators and original JSON.
    // Native keyPrefix is not supported by this adapter; consumers compose full, finite paths instead.
    keySeparator: never;
    pluralSeparator: never;
    parseInterpolation: false;
  }

  // Fast-path overloads checked before i18next's generic `TFunctionNonStrict` tuple
  // union. Without these, every `t(dynamicKey, { defaultValue })` call leaves `Key`
  // uninferred and distributes `TFunctionReturn` over all ~7.8k `ParseKeys`.
  interface TFunction<Ns extends Namespace = DefaultNamespace, KPrefix = undefined> {
    (
      key: string | string[],
      options: TOptions & { defaultValue: string; returnObjects: true; returnDetails?: false },
    ): unknown;
    (
      key: string | string[],
      defaultValue: string,
      options: TOptions & { returnObjects: true; returnDetails?: false },
    ): unknown;
    (
      key: string | string[],
      options: TOptions & { defaultValue: string; returnObjects?: false; returnDetails?: false },
    ): string;
    (
      key: string | string[],
      defaultValue: string,
      options?: TOptions & { returnObjects?: false; returnDetails?: false },
    ): string;
    <K extends AnyResourceKey>(
      key: K,
      options: TOptions & { returnObjects: true; returnDetails?: false },
    ): ResourceValue<MergedResources, K>;
    (
      key: KnownTextKey | KnownTextKey[],
      options?: TOptions & { returnObjects?: false; returnDetails?: false },
    ): string;
    (
      key: KnownTextKey | KnownTextKey[],
      options?: Record<string, string | number | null | undefined>,
    ): string;
  }
}
