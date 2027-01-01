import { Suspense, type ComponentProps } from 'react';
import { useTranslation } from 'react-i18next';

import { lazyPage } from '../../../lib/lazyPage';
import { Button } from '../../ui/button';
import { ErrorBoundary } from '../../ui/error-boundary';
import type { KeptList } from './TodoTab';

type KeptListProps = NonNullable<ComponentProps<typeof KeptList>>;

/** The kept messages and the to-do rows they are drawn with (docs/plans/web-ui-first-load.md). Search itself is on the
 *  first screen, so that the keyboard comes up inside the tap; the list under its empty field is not. */
export const LazyKeptList = lazyPage<KeptListProps>(() => import('./TodoTab').then((m) => m.KeptList));

/** `KeptList`, which draws nothing either until its first read is here. */
export function KeptListOnDemand(props: KeptListProps) {
  const { t } = useTranslation();
  return (
    <ErrorBoundary
      fallback={({ reset }) => (
        <section className="flex flex-col gap-1.5 pt-2">
          <h2 className="px-2.5 text-[12px] font-semibold text-muted">{t('todo.keptHeading')}</h2>
          <div role="alert" className="flex items-center justify-between gap-2 rounded-lg border border-destructive/40 bg-destructive/[0.06] px-3 py-2 text-xs text-destructive-ink">
            <span>{t('todo.keepLoadError')}</span>
            <Button type="button" variant="ghost" size="xs" onClick={reset} className="h-6 px-2 text-xs">{t('common.retry')}</Button>
          </div>
        </section>
      )}
    >
      <Suspense fallback={null}><LazyKeptList {...props} /></Suspense>
    </ErrorBoundary>
  );
}
