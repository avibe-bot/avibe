import { useContext, useMemo, useSyncExternalStore, type ReactNode } from 'react';

import { WorkbenchInboxStoreContext } from '@/context/WorkbenchInboxContext';

import type { TopicState } from './state';
import { countTopicUnread } from './unread';
import { TopicUnreadContext, NOTHING_UNREAD } from './useTopicUnread';

const NOT_LISTENING = () => () => undefined;

/** Counts the list's unread messages once for the page. ``list`` null (the switch
 *  is off): it listens to nothing and counts nothing. */
export const TopicUnreadProvider = ({ list, children }: { list: TopicState | null; children: ReactNode }) => {
  const inbox = useContext(WorkbenchInboxStoreContext);
  const store = list ? inbox : null;
  const map = useSyncExternalStore(
    store ? store.subscribe : NOT_LISTENING,
    () => store?.getSnapshot().unreadBySession ?? null,
  );
  const loaded = useSyncExternalStore(
    store ? store.subscribe : NOT_LISTENING,
    () => store?.getSnapshot().unreadLoaded === true,
  );
  const unread = useMemo(() => {
    if (!list) return NOTHING_UNREAD;
    // The Inbox's live map; until it is there, what the list's own answer counted;
    // and before any answer, the map the device kept, which the Inbox shows too.
    return countTopicUnread(list, loaded || !list.live ? map : null);
  }, [list, loaded, map]);
  return <TopicUnreadContext.Provider value={unread}>{children}</TopicUnreadContext.Provider>;
};
