// @vitest-environment jsdom
import * as React from 'react';
import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { createInstance } from 'i18next';
import { I18nextProvider, initReactI18next } from 'react-i18next';
import { afterEach, describe, expect, it, vi } from 'vitest';

import en from '../../../i18n/en.json';
import { ToastProvider } from '@/context/ToastProvider';
import * as familyDisplay from './familyDisplay';
import * as hostedTools from './hostedTools';
import { readyRegion } from './regionRead';
import type { TrackSourceMutation } from './mutationSettlement';
import type { HostedToolsStatus, Source } from './types';

const rowCounts = vi.hoisted(() => ({
  modelRows: 0,
}));

vi.mock('./SourceModelRow', async (importOriginal) => {
  const actual = await importOriginal<typeof import('./SourceModelRow')>();
  const ActualRow = actual.SourceModelRow;
  return {
    ...actual,
    SourceModelRow: React.memo(function InstrumentedSourceModelRow(props: React.ComponentProps<typeof ActualRow>) {
      rowCounts.modelRows += 1;
      return React.createElement(ActualRow, props);
    }),
  };
});

import { SourceDetailPanel } from './SourceDetailPanel';

const i18n = createInstance();
void i18n.use(initReactI18next).init({
  lng: 'en',
  fallbackLng: 'en',
  resources: { en: { translation: en } },
  interpolation: { escapeValue: false },
});

function buildLargeSource(modelCount: number): Source {
  return {
    id: 'src_relay',
    kind: 'api_key',
    vendor: 'openai',
    display_name: 'Large Relay',
    protocol: 'openai_chat',
    supply_channel: 'hub',
    billing: 'metered',
    state: { status: 'active' },
    last_discovered_at: '2026-10-30T10:00:00Z',
    base_url: 'https://relay.example.com/v1',
    credential_ref: 'vault:key',
    masked_credential: 'sk-••••1234',
    models: Array.from({ length: modelCount }, (_, index) => ({
      id: `provider/model-${String(index).padStart(3, '0')}`,
      display_name: `Model ${index}`,
      origin: index === 0 ? 'manual' : 'discovered',
      reasoning_efforts: [],
      reasoning_efforts_source: null,
    })),
  };
}

const emptyHostedTools: HostedToolsStatus = {
  tools: [],
};

const noopTrackMutation: TrackSourceMutation = async () => undefined as never;

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  rowCounts.modelRows = 0;
});

describe('SourceDetailPanel render & derivation performance', () => {
  it('re-renders zero model rows and skips collapse/capability derivations when typing in manual model draft', () => {
    const source = buildLargeSource(80);
    const collapseSpy = vi.spyOn(familyDisplay, 'collapseSourceModels');
    const capsSpy = vi.spyOn(hostedTools, 'modelCapabilities');

    render(
      <I18nextProvider i18n={i18n}>
        <ToastProvider>
          <SourceDetailPanel
            source={source}
            hostedTools={readyRegion(emptyHostedTools)}
            trackMutation={noopTrackMutation}
            onReauth={() => {}}
            onMutationCommitted={async () => {}}
          />
        </ToastProvider>
      </I18nextProvider>,
    );

    expect(rowCounts.modelRows).toBe(80);
    expect(collapseSpy).toHaveBeenCalledTimes(1);
    expect(capsSpy).toHaveBeenCalledTimes(80);

    rowCounts.modelRows = 0;
    collapseSpy.mockClear();
    capsSpy.mockClear();

    fireEvent.click(screen.getByRole('button', { name: en.settings.models.sourceDetail.action.addModel }));
    const draftInput = screen.getByPlaceholderText(en.settings.models.sourceDetail.col.id);
    for (const nextValue of ['c', 'cl', 'cla', 'clau', 'claude-4']) {
      fireEvent.change(draftInput, { target: { value: nextValue } });
    }

    // Before optimization: 6 state updates × 80 rows = 480 row renders + 480 modelCapabilities calls + 6 collapseSourceModels calls.
    expect(rowCounts.modelRows).toBe(0);
    expect(collapseSpy).toHaveBeenCalledTimes(0);
    expect(capsSpy).toHaveBeenCalledTimes(0);
  });

  it('re-renders only rows whose visibility flips during search filtering', () => {
    const source = buildLargeSource(80);
    const collapseSpy = vi.spyOn(familyDisplay, 'collapseSourceModels');

    render(
      <I18nextProvider i18n={i18n}>
        <ToastProvider>
          <SourceDetailPanel
            source={source}
            hostedTools={readyRegion(emptyHostedTools)}
            trackMutation={noopTrackMutation}
            onReauth={() => {}}
            onMutationCommitted={async () => {}}
          />
        </ToastProvider>
      </I18nextProvider>,
    );

    const searchInput = screen.getByLabelText(en.settings.models.sourceDetail.search);
    // Narrow down to a single model first.
    fireEvent.change(searchInput, { target: { value: 'model-042' } });
    rowCounts.modelRows = 0;
    collapseSpy.mockClear();

    // Refine query in a way that keeps the exact same single match visible ('provider/model-042').
    fireEvent.change(searchInput, { target: { value: 'r/model-042' } });
    fireEvent.change(searchInput, { target: { value: 'er/model-042' } });
    fireEvent.change(searchInput, { target: { value: 'provider/model-042' } });

    // Before optimization: 3 refinements × 80 rows = 240 row renders.
    // After optimization: visibility booleans are unchanged -> 0 row renders and 0 collapse calls.
    expect(rowCounts.modelRows).toBe(0);
    expect(collapseSpy).toHaveBeenCalledTimes(0);
  });
});
