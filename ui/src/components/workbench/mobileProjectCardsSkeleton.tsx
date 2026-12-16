import clsx from 'clsx';
import { useTranslation } from 'react-i18next';

import { Skeleton, SkeletonShimmer } from '../ui/skeleton';

const TITLE_WIDTHS = ['w-[72%]', 'w-[52%]', 'w-[64%]', 'w-[44%]', 'w-[58%]'];
const skeletonTitleWidth = (index: number) => TITLE_WIDTHS[index % TITLE_WIDTHS.length];

/** A line of text at `textClass`'s size: a box one line tall with a bar inside. */
export const TextLine = ({ textClass, barClass, className, titleIndex }: {
  textClass: string; barClass: string; className?: string; titleIndex?: number;
}) => (
  <span className={clsx('flex h-[1lh] min-w-0 items-center', textClass, className)}>
    <Skeleton className={clsx(barClass, titleIndex !== undefined && skeletonTitleWidth(titleIndex))} />
  </span>
);

/** Project cards on the phone's Projects page before the first list arrives (`MobileProjectRow`).
 *  `quiet` inside a larger skeleton that already announces itself. */
export const MobileProjectCardsSkeleton = ({ rows, quiet = false }: { rows: number; quiet?: boolean }) => {
  const { t } = useTranslation();
  return (
    <div role={quiet ? undefined : 'status'} aria-busy={quiet ? undefined : true} className="flex flex-col gap-2">
      {!quiet && <span className="sr-only">{t('common.loading')}</span>}
      {Array.from({ length: rows }, (_, index) => (
        <SkeletonShimmer key={index} className="rounded-xl border border-edge bg-surface shadow-elevation-0">
          <div className="flex items-center pr-1.5">
            <div className="flex min-w-0 flex-1 items-center gap-2.5 px-4 py-3.5">
              <Skeleton className="size-4 rounded-[4px]" />
              <TextLine textClass="flex-1 text-sm" barClass={clsx('h-2.5', skeletonTitleWidth(index + 2))} />
            </div>
          </div>
        </SkeletonShimmer>
      ))}
    </div>
  );
};
