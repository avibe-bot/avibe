import { useInstanceAuthorization } from '../../../context/InstanceAuthorizationContext';
import { useTodos } from './TodosContext';
import { listedTodoCount, waitingTodos } from './todoStore';

/** What waits on the to-do list while nothing is unread and no request waits (ui/design: inbox/todo-count/*):
 *  `urgent`, the quiet number on the Inbox icon; `open`, all the rows the Inbox opens with then, for the hover panel's
 *  line. Only what is urgent stands on the icon (owner, 2027-01-02): the others he leaves lying on purpose, and a number
 *  that stands there for days disturbs. Each came with a message that was counted as unread. From the store the rows come
 *  from, so it costs no read of its own. 0 until both have answered: a quiet number that turns into a coloured one a
 *  second later would be untrue.
 *  `badge`: what the icon counts in colour; `totalUnread`: with the kinds whose notifications are off. */
export function useQuietTodoCount({ badge, totalUnread, unreadLoaded }: {
  badge: number;
  totalUnread: number;
  unreadLoaded: boolean | undefined;
}): { urgent: number; open: number } {
  const { capabilities } = useInstanceAuthorization();
  const { todos, todosStatus, todosLoadedOnce } = useTodos();
  if (badge > 0 || totalUnread > 0 || unreadLoaded !== true) return { urgent: 0, open: 0 };
  if (!capabilities.can_manage_instance || todosStatus === 'forbidden' || !todosLoadedOnce) return { urgent: 0, open: 0 };
  return { urgent: waitingTodos(todos).filter((each) => each.hurry === 'urgent').length, open: listedTodoCount(todos) };
}
