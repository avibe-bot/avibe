import type { TopicRowData } from '@/lib/topicList/types';

/** Long-press hold duration (ms) before opening a topic's action sheet on touch/phone. */
export const TOPIC_LONG_PRESS_MS = 480;

export type TopicMenuMode = 'popover' | 'sheet';

export type TopicMenuHandler = (
  topic: TopicRowData,
  anchorEl: HTMLElement | null,
  mode?: TopicMenuMode,
) => void;
