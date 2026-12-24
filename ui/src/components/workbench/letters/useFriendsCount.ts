// Lightweight hook for `GET /api/mail/friends/count` -> `{ waiting: N }` built
// directly on `useLettersResource` so 「好友申请 · N」 stands without the big read.
import { defaultFriendsClient, type FriendsCountSnapshot, type FriendsRefusal } from './friendsApi';
import { useLettersResource } from './useLettersResource';

const EMPTY_COUNT: FriendsCountSnapshot = { available: true, waiting: 0 };

export function useFriendsCount() {
  const resource = useLettersResource<FriendsCountSnapshot, FriendsRefusal>({
    read: defaultFriendsClient.getCount,
    event: 'friends',
    empty: EMPTY_COUNT,
  });
  return {
    enabled: resource.enabled,
    available: resource.available,
    reason: resource.reason,
    waiting: resource.snapshot?.available === true ? resource.snapshot.waiting : 0,
    loaded: resource.loaded,
    loading: resource.loading,
    loadError: resource.loadError,
    refresh: resource.refresh,
  };
}

export type UseFriendsCountState = ReturnType<typeof useFriendsCount>;
