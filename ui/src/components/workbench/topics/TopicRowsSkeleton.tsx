import { useTranslation } from 'react-i18next';
import clsx from 'clsx';

import { Skeleton, SkeletonShimmer } from '@/components/ui/skeleton';

import { TextLine } from '../mobileProjectCardsSkeleton';

const TITLE_WIDTHS = ['w-[72%]', 'w-[52%]', 'w-[64%]', 'w-[44%]', 'w-[58%]'];
const SENTENCE_WIDTHS = ['w-[56%]', 'w-[42%]', 'w-[50%]', 'w-[36%]', 'w-[46%]'];

/** Skeleton rows matching `TopicRow` and `InboxRow`'s exact 54px (`min-h-[3.375rem]`) height,
 *  24px face, and two-line layout. Kept in its own module so Inbox surfaces do not pull
 *  `TopicRow` (and its topic-list-only i18n keys) into the first-screen bundle. */
export function TopicRowsSkeleton({ rows }: { rows: number }) {
  const { t } = useTranslation();
  return (
    <SkeletonShimmer label={t('common.loading')} className="flex flex-col gap-0.5 rounded-lg">
      {Array.from({ length: rows }, (_, index) => (
        <div key={index} className="flex min-h-[3.375rem] items-center gap-2.5 px-3 py-2">
          <Skeleton className="size-6 shrink-0 rounded-full" />
          <div className="flex min-w-0 flex-1 flex-col gap-0.5">
            <div className="flex items-center gap-2">
              <TextLine
                textClass="flex-1 text-scope-row leading-5"
                barClass={clsx('h-2.5', TITLE_WIDTHS[index % TITLE_WIDTHS.length])}
              />
            </div>
            <div className="flex items-baseline gap-4">
              <TextLine
                textClass="min-w-0 flex-1 text-scope-body leading-4"
                barClass={clsx('h-2', SENTENCE_WIDTHS[index % SENTENCE_WIDTHS.length])}
              />
              <TextLine textClass="shrink-0 text-scope-meta leading-4" barClass="h-2 w-7" />
            </div>
          </div>
        </div>
      ))}
    </SkeletonShimmer>
  );
}
