import { useInstanceAuthorization } from '../../../context/InstanceAuthorizationContext';
import { useTodos } from './TodosContext';
import { listedTodoCount } from './todoStore';

/** The number the Inbox icon shows quietly (owner, 2027-01-02; ui/design: inbox/todo-count/*): open to-dos, only while
 *  nothing is unread and no request waits. It is the number of rows the Inbox opens with then (「都看完了，还有这些在
 *  等你」) and of its 待办 tab, from the same store, so it costs no read of its own. 0 until both have answered: a quiet
 *  number that turns into a coloured one a second later would be untrue.
 *  `badge`: what the icon counts in colour; `totalUnread`: with the kinds whose notifications are off. */
export function useQuietTodoCount({ badge, totalUnread, unreadLoaded }: {
  badge: number;
  totalUnread: number;
  unreadLoaded: boolean | undefined;
}): number {
  const { capabilities } = useInstanceAuthorization();
  const { todos, todosStatus, todosLoadedOnce } = useTodos();
  if (badge > 0 || totalUnread > 0 || unreadLoaded === false) return 0;
  if (!capabilities.can_manage_instance || todosStatus === 'forbidden' || !todosLoadedOnce) return 0;
  return listedTodoCount(todos);
}
