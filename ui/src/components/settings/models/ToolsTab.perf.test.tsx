// @vitest-environment jsdom
import { cleanup, render } from '@testing-library/react';
import { createInstance } from 'i18next';
import { I18nextProvider, initReactI18next } from 'react-i18next';
import { afterEach, describe, expect, it, vi } from 'vitest';

import en from '../../../i18n/en.json';
import * as hostedTools from './hostedTools';
import { readyRegion } from './regionRead';
import { ToolsTab } from './ToolsTab';
import type { HostedToolName, HostedToolsStatus, Source } from './types';

const i18n = createInstance();
void i18n.use(initReactI18next).init({
  lng: 'en',
  fallbackLng: 'en',
  resources: { en: { translation: en } },
  interpolation: { escapeValue: false },
});

const sources: Source[] = [
  {
    id: 'src_openai',
    kind: 'api_key',
    vendor: 'openai',
    display_name: 'OpenAI',
    protocol: 'openai_chat',
    supply_channel: 'hub',
    billing: 'metered',
    state: { status: 'active' },
    last_discovered_at: null,
    models: [],
    base_url: null,
    credential_ref: null,
    masked_credential: 'sk-•••',
  },
];

const status: HostedToolsStatus = {
  tools: [
    {
      name: 'web_search',
      enabled: true,
      prefer_native: true,
      services: {},
      service_order: [],
      executor_order: null,
      effective_order: [],
      executor_candidates: [],
      status: { latest_ok: null, refused: [], verified: [] },
    },
    {
      name: 'x_search',
      enabled: true,
      executor_order: null,
      effective_order: [],
      executor_candidates: [],
      status: { latest_ok: null, refused: [], verified: [] },
    },
    {
      name: 'image_generate',
      enabled: true,
      default_model: null,
      effective_default: null,
      models: [],
      image_offered_by: ['openai'],
      status: { latest_ok: null, refused: [], verified: [] },
    },
  ],
};

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

describe('ToolsTab render & derivation performance', () => {
  it('skips recomputing refusalSummary on unchanged tool cards when another tool becomes pending', () => {
    const summarySpy = vi.spyOn(hostedTools, 'refusalSummary');
    const read = readyRegion(status);
    const onSave = vi.fn();
    const onClear = vi.fn();
    const onRetry = vi.fn();

    const { rerender } = render(
      <I18nextProvider i18n={i18n}>
        <ToolsTab
          read={read}
          sources={sources}
          pending={new Set<HostedToolName>()}
          onSave={onSave}
          onClear={onClear}
          onRetry={onRetry}
        />
      </I18nextProvider>,
    );

    expect(summarySpy).toHaveBeenCalledTimes(3);
    summarySpy.mockClear();

    // Toggling pending state for web_search only should not recompute refusalSummary for any tool.
    rerender(
      <I18nextProvider i18n={i18n}>
        <ToolsTab
          read={read}
          sources={sources}
          pending={new Set<HostedToolName>(['web_search'])}
          onSave={onSave}
          onClear={onClear}
          onRetry={onRetry}
        />
      </I18nextProvider>,
    );

    expect(summarySpy).toHaveBeenCalledTimes(0);
  });
});
