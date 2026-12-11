import { createContext, useContext } from 'react';

export type OpenNewSessionSheet = (options?: { draft?: string }) => void;

/** Opens the shell's `NewSessionSheet` (optionally seeded with a draft) from a routed page. */
export const NewSessionSheetContext = createContext<OpenNewSessionSheet | null>(null);

export const useOpenNewSessionSheet = (): OpenNewSessionSheet | null => useContext(NewSessionSheetContext);
