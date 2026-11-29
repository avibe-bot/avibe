// On-demand Model Hub helpers for the Vibey new-model hint inside AgentRoutePicker.
// Kept out of the picker's static import graph so Model Hub modules stay off the
// first-screen bundle until a Vibey menu actually opens.
import { addModelsToBackend, type AddModelsResult } from './addModels';
import { chosenCandidate, hintedCandidates } from './backendCatalog';
import { modelsApi } from './modelsApi';
import type { ModelCandidate } from './types';

export const SUPPLIERS_CHANGED_REASON = 'settings.models.gateway.catalog.saveSuppliersChanged' as const;

export async function loadVibeyNewModelHints(): Promise<ModelCandidate[]> {
  const read = await modelsApi.getAgentModelCandidates('vibey');
  return hintedCandidates(read);
}

export async function addVibeyHintedModel(candidate: ModelCandidate): Promise<AddModelsResult> {
  return addModelsToBackend(modelsApi, 'vibey', [chosenCandidate(candidate)]);
}
