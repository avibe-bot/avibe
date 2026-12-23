import type { TopicRowData } from '@/lib/topicList/types';

export type TopicMenuMode = 'popover' | 'sheet';

export type TopicMenuHandler = (
  topic: TopicRowData,
  anchorEl: HTMLElement | null,
  mode?: TopicMenuMode,
) => void;
