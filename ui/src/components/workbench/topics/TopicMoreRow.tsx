import { ChevronDown } from 'lucide-react';
import clsx from 'clsx';
import { useTranslation } from 'react-i18next';

/** 「加载更多」 at the end of a place's topics, the button the list of Projects has. */
export function TopicMoreRow({ flipId, onMore, sidebar, inGroup = true }: {
  flipId: string;
  onMore: () => void;
  sidebar?: boolean;
  /** In the sidebar the chevron stands under the faces, which a Project indents. */
  inGroup?: boolean;
}) {
  const { t } = useTranslation();
  return (
    <button
      type="button"
      data-topics-more=""
      data-flip-id={flipId}
      onClick={onMore}
      className={sidebar
        ? clsx('flex items-center gap-1.5 rounded-md py-1.5 pr-2.5 text-left text-[11px] font-medium text-muted transition hover:bg-wash hover:text-foreground', inGroup ? 'pl-[30px]' : 'pl-3.5')
        : 'flex items-center justify-center gap-2 rounded-lg px-3 py-2.5 text-[12px] font-medium text-cyan-ink transition hover:bg-cyan/[0.06]'}
    >
      <ChevronDown className={sidebar ? 'size-3' : 'size-3.5'} />
      {t(sidebar ? 'workbench.sessionsLoadMore' : 'projects.loadMore')}
    </button>
  );
}
