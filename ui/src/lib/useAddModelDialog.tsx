import { useEffect, useState, type ReactNode } from 'react';

import type { AgentBackend } from '../components/settings/models/types';
import { hubCatalogModels, useAddModelAvailable, type BackendModels } from './backendModels';
import { LazyDialog } from '../components/ui/lazy-dialog';
import { withCopy } from '../i18n/surfaceCopy';
import { lazyPage } from './lazyPage';

// The add dialog's code (with the model editor and picker it opens) loads when a picker first
// opens it: the composer's model picker that offers this exit is on the first screen.
// Its copy is the Settings surface's (src/i18n/surfaceCopy.ts), which loads with it.
const AddModelsDialog = lazyPage(() =>
  withCopy('settings', () => import('../components/settings/models/AddModelsDialog'))
    .then((module) => module.AddModelsDialog),
);

/**
 * A model picker's "Add model" exit, opened in place: the add dialog over the
 * picker's own surface, saving at once, and handing back the first model it
 * added — with the list the write left, so the picker judges the new model's
 * efforts by what was just saved — so the picker can select it. `open` is null when no exit is shown
 * (`useAddModelAvailable`); the dialog, once opened, outlives the menu that
 * opened it — closing the menu is how a picker makes room for it.
 *
 * The host renders `dialog` wherever it renders anything; it is a portal.
 */
export function useAddModelDialog(
  backend: string,
  enabled: boolean,
  onAdded: (modelId: string | null, catalog: BackendModels | null) => void,
): { open: (() => void) | null; dialog: ReactNode } {
  const available = useAddModelAvailable(backend, enabled);
  // Fetched as soon as the exit is offered, so a click finds the dialog already here.
  useEffect(() => {
    if (available) void AddModelsDialog.preload().catch(() => undefined);
  }, [available]);
  const [adding, setAdding] = useState<AgentBackend | null>(null);
  return {
    open: available ? () => setAdding(backend as AgentBackend) : null,
    dialog: adding && (
      <LazyDialog onFailed={() => setAdding(null)}>
      <AddModelsDialog
        open
        backend={adding}
        onClose={() => setAdding(null)}
        onAdded={(ids, agent) => {
          setAdding(null);
          const catalog = hubCatalogModels(agent, adding);
          // Only auto-select a model the Hub catalog reports as currently routeable;
          // a retained unrouteable addition refreshes the catalog without picking it.
          const picked = catalog
            ? (ids.find((id) => catalog.models.includes(id)) ?? null)
            : (ids[0] ?? null);
          if (picked || catalog) onAdded(picked, catalog);
        }}
      />
      </LazyDialog>
    ),
  };
}
