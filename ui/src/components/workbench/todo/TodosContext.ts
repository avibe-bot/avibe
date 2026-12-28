import { createContext, useContext, useSyncExternalStore } from 'react';

import type { KeepItem, StruckTodoItem, TodoHurry, TodoItem } from '../../../lib/apiClient/types';
import { INERT_TODO_STORE, type AddTodoInput, type SetKeepInput, type TodoStore, type TodoStoreSnapshot } from './todoStore';

export interface TodosContextValue {
  store: TodoStore;
  /** True when the reader may view and act on shared to-dos (owner, admin, member; never viewer). */
  canManageTodos: boolean;
  addTodo: (input: AddTodoInput) => void;
  strikeTodo: (todo: TodoItem) => void;
  putBackTodo: (crossed: StruckTodoItem) => void;
  setTodoHurry: (todo: TodoItem, hurry: TodoHurry) => void;
  setKeep: (input: SetKeepInput) => void;
  /** Remove a saved item from the list and offer a one-tap Undo toast that restores its old spot. */
  unkeepWithUndo: (keep: KeepItem) => void;
  refreshTodos: () => void;
  refreshKeeps: () => void;
}

const noop = () => {};

export const INERT_TODOS_CONTEXT: TodosContextValue = {
  store: INERT_TODO_STORE,
  canManageTodos: false,
  addTodo: noop,
  strikeTodo: noop,
  putBackTodo: noop,
  setTodoHurry: noop,
  setKeep: noop,
  unkeepWithUndo: noop,
  refreshTodos: noop,
  refreshKeeps: noop,
};

export const TodosContext = createContext<TodosContextValue>(INERT_TODOS_CONTEXT);

export function useTodosContext(): TodosContextValue {
  return useContext(TodosContext);
}

export function useTodos(): TodoStoreSnapshot {
  const { store } = useContext(TodosContext);
  return useSyncExternalStore(store.subscribe, store.getSnapshot, store.getSnapshot);
}
