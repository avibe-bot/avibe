import { useCallback, useEffect, useMemo, useRef, type ReactNode } from 'react';
import { useTranslation } from 'react-i18next';

import { ApiError, useApi, type KeepItem, type StruckTodoItem, type TodoHurry, type TodoItem } from '../../../context/ApiContext';
import { useInstanceAuthorization } from '../../../context/InstanceAuthorizationContext';
import { useToast } from '../../../context/ToastContext';
import { useLatestRef } from '../../../lib/useLatestRef';
import { TodosContext, type TodosContextValue } from './TodosContext';
import { TodoStore, type AddTodoInput, type AnswerEndingInput, type SetKeepInput } from './todoStore';

const COALESCED_REFRESH_MS = 300;

export function TodosProvider({ children }: { children: ReactNode }) {
  const api = useApi();
  const { showToast } = useToast();
  const { t } = useTranslation();
  const { capabilities, provisional } = useInstanceAuthorization();

  // Owner, admin, and member have can_manage_instance === true; Viewer has false.
  // A 403 from GET /api/todos also marks the store forbidden so capability and server always agree.
  const canManage = Boolean(capabilities.can_manage_instance);
  const canRead = Boolean(capabilities.can_read_instance || capabilities.can_chat || capabilities.can_manage_instance);

  const tRef = useLatestRef(t);
  const showToastRef = useLatestRef(showToast);

  const store = useMemo(
    () =>
      new TodoStore({
        getTodos: () => api.getTodos(),
        putMessageTodo: (sessionId, messageId, body) => api.putMessageTodo(sessionId, messageId, body),
        getKeeps: () => api.getKeeps(),
        putMessageKeep: (sessionId, messageId, body) => api.putMessageKeep(sessionId, messageId, body),
        answerEndTopic: (sessionId, messageId, choice) => api.answerEndTopic(sessionId, messageId, choice),
        getSessionMessages: (sessionId, params) => api.listSessionMessages(sessionId, params),
      }),
    [api],
  );

  useEffect(() => {
    store.activate();
    store.setHooks({
      onTodoError: (error) => {
        if (error instanceof ApiError && error.code === 'message_changed') {
          showToastRef.current(tRef.current('chat.react.changed'));
          return;
        }
        // Late PUT on an already-decided ending row returns 409 already_handled: reload silently.
        if (error instanceof ApiError && error.status === 409 && error.code === 'already_handled') {
          return;
        }
        if (error instanceof ApiError && error.status === 409) {
          showToastRef.current(tRef.current('todo.topicEnded'));
          return;
        }
        showToastRef.current(tRef.current('todo.saveFailed'), 'error');
      },
      onEndingError: (error) => {
        if (error instanceof ApiError && error.code === 'message_changed') {
          showToastRef.current(tRef.current('chat.react.changed'));
          return;
        }
        if (error instanceof ApiError && error.status === 409 && error.code === 'already_handled') {
          return;
        }
        if (error instanceof ApiError && error.status === 409) {
          showToastRef.current(tRef.current('todo.topicEnded'));
          return;
        }
        showToastRef.current(tRef.current('todo.answerFailed'), 'error');
      },
      onKeepError: (error, keepId) => {
        if (error instanceof ApiError && error.code === 'message_changed') {
          showToastRef.current(tRef.current('chat.react.changed'));
          return;
        }
        showToastRef.current(
          tRef.current('todo.keepSaveFailed'),
          'error',
          undefined,
          keepId ? { replaceKey: `keep:${keepId}` } : undefined,
        );
      },
    });
    return () => store.dispose();
  }, [showToastRef, store, tRef]);

  const canManageRef = useLatestRef(canManage);
  const canReadRef = useLatestRef(canRead);

  // Initial load and capability changes (wait while authorization is provisional on cold start).
  const initialLoadedRef = useRef(false);
  useEffect(() => {
    if (provisional) return;
    initialLoadedRef.current = true;
    if (canManage) {
      void store.refreshTodos();
    } else {
      store.markTodosForbidden();
    }
    if (canRead) {
      void store.refreshKeeps();
    }
  }, [canManage, canRead, provisional, store]);

  // Live SSE updates: todos.changed, keeps.changed, message/room changes affecting known rooms, and reconnect.
  useEffect(() => {
    if (provisional) return undefined;
    let sawFirstConnect = false;
    return api.connectWorkbenchEvents({
      onConnected: () => {
        if (!sawFirstConnect) {
          sawFirstConnect = true;
          // Initial mount already triggered a read; only catch up if neither is still in flight. One that failed
          // (started without a net) is made up for here, or nothing would read it again.
          const { todosStatus, todosLoadedOnce, keepsStatus, keepsLoadedOnce } = store.getSnapshot();
          if (canManageRef.current && !store.isTodosReadInFlight() && (todosLoadedOnce || todosStatus === 'failed')) {
            void store.refreshTodos();
          }
          if (canReadRef.current && !store.isKeepsReadInFlight() && (keepsLoadedOnce || keepsStatus === 'failed')) {
            void store.refreshKeeps();
          }
          return;
        }
        if (canManageRef.current) void store.refreshTodos();
        if (canReadRef.current) void store.refreshKeeps();
      },
      onTodosChanged: () => {
        if (canManageRef.current) void store.refreshTodos();
      },
      onKeepsChanged: () => {
        if (canReadRef.current) void store.refreshKeeps();
      },
      onMessageNew: (message) => {
        if (canManageRef.current && message.session_id && store.hasTodoRoom(message.session_id)) {
          store.scheduleTodosRefresh(COALESCED_REFRESH_MS);
        }
      },
      onMessageUpdated: (message) => {
        if (canManageRef.current && message.session_id && store.hasTodoRoom(message.session_id)) {
          store.scheduleTodosRefresh(COALESCED_REFRESH_MS);
        }
        if (canReadRef.current && message.session_id && store.hasKeepRoom(message.session_id)) {
          store.scheduleKeepsRefresh(COALESCED_REFRESH_MS);
        }
      },
      onQueueUpdated: (data) => {
        // Queued quoted replies (and removing a queued answer) update a to-do's answered state
        // before message.new fires, emitting only queue.updated.
        if (canManageRef.current && data.session_id && store.hasTodoRoom(data.session_id)) {
          store.scheduleTodosRefresh(COALESCED_REFRESH_MS);
        }
      },
      onSessionActivity: (activity) => {
        const isArchive = activity.event === 'archived';
        const isRestore = activity.event === 'restored' || activity.restored === true;
        if (isArchive) {
          if (canManageRef.current && activity.session_id && store.hasTodoRoom(activity.session_id)) {
            store.scheduleTodosRefresh(COALESCED_REFRESH_MS);
          }
          if (canReadRef.current && activity.session_id && store.hasKeepRoom(activity.session_id)) {
            store.scheduleKeepsRefresh(COALESCED_REFRESH_MS);
          }
        } else if (isRestore) {
          // A topic archived earlier may have no row currently visible, so always refresh on restore.
          if (canManageRef.current) store.scheduleTodosRefresh(COALESCED_REFRESH_MS);
          if (canReadRef.current) store.scheduleKeepsRefresh(COALESCED_REFRESH_MS);
        }
      },
      onProjectsChanged: () => {
        // Project archive/restore hides or brings back its topics' to-dos.
        if (canManageRef.current) store.scheduleTodosRefresh(COALESCED_REFRESH_MS);
      },
      onBotsChanged: ({ order_only }) => {
        // Bot removal/re-addition hides or restores its rooms in both lists.
        if (order_only) return;
        if (canManageRef.current) store.scheduleTodosRefresh(COALESCED_REFRESH_MS);
        if (canReadRef.current) store.scheduleKeepsRefresh(COALESCED_REFRESH_MS);
      },
      onAuthorizationChanged: () => {
        store.resetForAuthorizationChange();
        if (canManageRef.current) void store.refreshTodos();
        else store.markTodosForbidden();
        if (canReadRef.current) void store.refreshKeeps();
      },
    });
  }, [api, canManageRef, canReadRef, provisional, store]);

  const addTodo = useCallback((input: AddTodoInput) => {
    store.addTodo(input);
  }, [store]);

  const strikeTodo = useCallback((todo: TodoItem) => {
    store.strikeTodo(todo);
  }, [store]);

  const putBackTodo = useCallback((crossed: StruckTodoItem) => {
    store.putBackTodo(crossed);
  }, [store]);

  const setTodoHurry = useCallback((todo: TodoItem, hurry: TodoHurry) => {
    store.setTodoHurry(todo, hurry);
  }, [store]);

  const answerEnding = useCallback(async (input: AnswerEndingInput & { onEnded?: () => void }) => {
    const result = await store.answerEnding(input);
    if (input.answer === 'end' && result?.outcome === 'accepted') {
      const undoToken = typeof result.undo_token === 'string' && result.undo_token ? result.undo_token : undefined;
      showToastRef.current(tRef.current('topics.ended'), 'success', {
        label: tRef.current('common.undo'),
        onClick: () =>
          void api
            .restoreSession(input.sessionId, undoToken ? { undo: true, undoToken } : { undo: true })
            .catch((err: { code?: string }) =>
              showToastRef.current(
                tRef.current(
                  err?.code === 'project_archived'
                    ? 'chat.archived.projectArchivedUnnamed'
                    : 'chat.archived.restoreFailed',
                ),
                'error',
              ),
            ),
      });
      input.onEnded?.();
    }
    return result;
  }, [api, showToastRef, store, tRef]);

  const setKeep = useCallback((input: SetKeepInput) => {
    store.setKeep(input);
  }, [store]);

  const unkeepWithUndo = useCallback((keep: KeepItem) => {
    const sessionId = keep.session_id;
    if (!sessionId) return;
    const words = keep.words ? { text: keep.words.text, nth: keep.words.nth } : null;
    const optimistic = {
      id: keep.id,
      partner: keep.partner ?? null,
      topic: keep.topic ?? null,
      title: keep.title ?? null,
      agent_backend: keep.agent_backend ?? null,
      line: keep.line ?? '',
      at: keep.at,
    };
    store.setKeep({
      sessionId,
      messageId: keep.message_id,
      words,
      kept: false,
      optimistic,
    });
    showToastRef.current(
      tRef.current('todo.unsaved'),
      'success',
      {
        label: tRef.current('common.undo'),
        onClick: () => {
          // Put the row back at its original saved timestamp and position right away.
          store.setKeep({
            sessionId,
            messageId: keep.message_id,
            words,
            kept: true,
            at: keep.at,
            optimistic,
          });
        },
      },
      { replaceKey: `keep:${keep.id}` },
    );
  }, [showToastRef, store, tRef]);

  const refreshTodos = useCallback(() => {
    void store.refreshTodos();
  }, [store]);

  const refreshKeeps = useCallback(() => {
    void store.refreshKeeps();
  }, [store]);

  const value = useMemo<TodosContextValue>(
    () => ({
      store,
      canManageTodos: canManage,
      addTodo,
      strikeTodo,
      putBackTodo,
      setTodoHurry,
      answerEnding,
      setKeep,
      unkeepWithUndo,
      refreshTodos,
      refreshKeeps,
    }),
    [
      addTodo,
      answerEnding,
      canManage,
      putBackTodo,
      refreshKeeps,
      refreshTodos,
      setKeep,
      setTodoHurry,
      store,
      strikeTodo,
      unkeepWithUndo,
    ],
  );

  return <TodosContext.Provider value={value}>{children}</TodosContext.Provider>;
}
