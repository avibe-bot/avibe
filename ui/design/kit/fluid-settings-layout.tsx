// Proposal: settings routes for 信息茧房 render in the fluid content width like Model Hub;
// in the product this is the route joining SettingsLayout's fluid list
// (`ui/src/components/settings/SettingsLayout.tsx`). Delete this file when it ships.
import type { ReactNode } from 'react';
import { Route, Routes } from 'react-router-dom';

import { SettingsLayout } from '@/components/settings/SettingsLayout';

/**
 * Reuses the shipped `SettingsLayout` verbatim (header, capability-filtered nav rail,
 * AccountMenu, and responsive rail width) and widens ONLY its `<Outlet />` content pane
 * to the fluid full-height surface used by Model Hub.
 */
export const fluidSettingsPage = (path: string, element: ReactNode) => () => (
  <div className="design-fluid-settings-pane h-full min-h-0">
    <style>{`
      .design-fluid-settings-pane > div > div > section {
        overflow: hidden;
        display: flex;
        flex-direction: column;
      }
      .design-fluid-settings-pane > div > div > section > div {
        max-width: none;
        height: 100%;
        min-height: 0;
        padding: 0;
        display: flex;
        flex-direction: column;
      }
    `}</style>
    <Routes>
      <Route path="/settings" element={<SettingsLayout />}>
        <Route path={path} element={element} />
      </Route>
    </Routes>
  </div>
);
