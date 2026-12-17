import { createContext, useContext } from 'react';
import type { ApiContextType } from './ApiContext';

export const ApiContext = createContext<ApiContextType | undefined>(undefined);

export const useOptionalApi = () => useContext(ApiContext);
