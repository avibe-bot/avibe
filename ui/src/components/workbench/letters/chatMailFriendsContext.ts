// Shared `useFriends` snapshot for a partner's chat page so `@` contact mentions
// and any number of in-chat proposal cards share a single `/api/mail/friends` read.
import { createContext } from 'react';

import type { UseFriendsState } from './useFriends';

export const ChatMailFriendsContext = createContext<UseFriendsState | null>(null);
