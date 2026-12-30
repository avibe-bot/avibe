/* @vitest-environment jsdom */
import { cleanup, render } from '@testing-library/react';
import { createInstance } from 'i18next';
import { I18nextProvider, initReactI18next } from 'react-i18next';
import { afterEach, expect, it, vi } from 'vitest';

vi.mock('../../context/BotsContext', () => ({ useBots: () => ({ botForSession: () => undefined, displayName: () => '' }) }));

import type { WorkbenchMessage } from '../../context/ApiContext';
import en from '../../i18n/en.json';
import { HarnessGroup } from './HarnessGroup';

const i18n = createInstance();
void i18n.use(initReactI18next).init({ lng: 'en', resources: { en: { translation: en } }, interpolation: { escapeValue: false } });

afterEach(cleanup);

const row = (id: string, metadata: Record<string, unknown>) => ({
  id, type: 'harness', author: 'harness', source: 'harness', author_name: 'agent_run', session_id: 'ses_target', text: 'words', content: {}, metadata,
  source_session_id: 'ses_worker', source_session_title: 'Another conversation',
}) as unknown as WorkbenchMessage;

const folded = (latest: WorkbenchMessage) => render(
  <I18nextProvider i18n={i18n}>
    <HarnessGroup groupKey="g" members={[row('a', {}), latest]} expanded={false} onToggle={() => {}} />
  </I18nextProvider>,
).container.textContent;

it('names who wrote the latest message of a folded group, not the conversation it is about', () => {
  expect(folded(row('b', { matter: 'note' }))).toContain('System reminder');
  cleanup();
  expect(folded(row('c', { matter: 'plan' }))).toContain("The agent's plan");
  cleanup();
  expect(folded(row('d', {}))).toContain('Another conversation');
});
